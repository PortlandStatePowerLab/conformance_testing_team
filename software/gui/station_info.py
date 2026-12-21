"""Station identity and equipment metadata shown by the schedule editor.

The station is identified by a hostname passed in (falling back to this
machine's), so the GUI can be previewed off-station. Loading equipment also
refreshes its public copy unless asked not to.
"""

from __future__ import annotations

import json
import math
import re
import socket
from pathlib import Path
from typing import Any

from software.common.paths import SOFTWARE_DIRECTORY
from software.cta.cta_operational_states import EXPECTED_STATES_BY_ACTION
from software.gui.run_control import _read_json
from software.scheduling.schedule_parser import ADVANCED_UNIT_CODES, CTA_ACTION_CODES


STATION_HOSTNAME = re.compile(r"WH[-_]?station[-_]?(\d+)\Z", re.IGNORECASE)
DEFAULT_EQUIPMENT_DIRECTORY = SOFTWARE_DIRECTORY.parent / "saved_data" / "private" / "equipment"
EQUIPMENT_FIELDS = {
    "manufacturer": str, "model_number": str, "year": int, "voltage": str,
    "capacity_gallons": int, "station_id": str, "date_added": str,
    "equipment_id": str, "display_name": str,
}


OPTIONAL_EQUIPMENT_FIELDS = ("temperature_setpoint_f",)
MINIMUM_EQUIPMENT_YEAR = 1900

CTA_ACTION_FIELDS = {
    "advanced_load_up": [
        "event_duration_minutes", "advanced_value", "advanced_units", "advanced_efficiency",
    ],
    "outside_communication": [],
}
DEFAULT_CTA_ACTION_FIELDS = ["event_duration_minutes"]
WATER_DRAW_FIELDS = [
    "draw_type", "target_volume_gal", "expected_flow_gpm", "temp_drop_f", "max_draw_minutes",
]


def _check_equipment_fields(value: dict[str, Any], hostname: str) -> None:
    """Raise ValueError unless a private equipment record is complete and typed."""
    from software.station.equipment_metadata import FHR_ELEMENT_RELEASE_FIELD, fhr_release_on_element_cut_out

    missing = sorted(set(EQUIPMENT_FIELDS).difference(value))
    # Optional fields: the setpoint, and whether FHR draws may start at element cut-out.
    extra = sorted(set(value).difference(
        set(EQUIPMENT_FIELDS) | set(OPTIONAL_EQUIPMENT_FIELDS) | {FHR_ELEMENT_RELEASE_FIELD}
    ))
    if missing or extra:
        raise ValueError(
            f"equipment fields invalid; missing={missing}, unexpected={extra}"
        )
    for field, expected_type in EQUIPMENT_FIELDS.items():
        if not isinstance(value[field], expected_type) or isinstance(value[field], bool):
            raise ValueError(f"equipment field {field} must be {expected_type.__name__}")
    if value["station_id"] != hostname:
        raise ValueError(
            f"equipment station_id {value['station_id']!r} does not match "
            f"Pi hostname {hostname!r}"
        )
    if value["year"] < MINIMUM_EQUIPMENT_YEAR or value["capacity_gallons"] <= 0:
        raise ValueError("equipment year and capacity must be positive")
    if "temperature_setpoint_f" in value and (
        isinstance(value["temperature_setpoint_f"], bool)
        or not isinstance(value["temperature_setpoint_f"], (int, float))
        or not math.isfinite(float(value["temperature_setpoint_f"]))
    ):
        raise ValueError("equipment temperature_setpoint_f must be finite")
    fhr_release_on_element_cut_out(value)  # raises unless absent, true, or false


def _public_equipment_directory(directory: Path) -> Path:
    """Where the public copy of records in ``directory`` is written."""
    if directory.parent.name == "private":
        return directory.parent.parent / "equipment"
    return directory.parent / "public_equipment"


def load_station_equipment(
    hostname: str,
    directory: Path = DEFAULT_EQUIPMENT_DIRECTORY,
    *,
    refresh_public: bool = True,
) -> dict[str, Any]:
    """Load descriptive equipment data selected by the station hostname.

    Args:
        hostname: A WH-station<number> name; selects ``<hostname>.json``.
        directory: The private equipment directory.
        refresh_public: Also rewrite the public (shareable) copy of the record.

    Raises:
        ValueError: if the hostname or the record is invalid or missing.
    """
    station_suffix_from_hostname(hostname)
    try:
        value = _read_json(directory / f"{hostname}.json")
    except FileNotFoundError as exc:
        raise ValueError(f"equipment information not configured for {hostname}") from exc
    if not isinstance(value, dict):
        raise ValueError("equipment information must be a JSON object")
    _check_equipment_fields(value, hostname)
    if refresh_public:
        from software.station.equipment_metadata import generate_public_equipment

        generate_public_equipment(directory / f"{hostname}.json", _public_equipment_directory(directory))
    return value


def station_suffix_from_hostname(hostname: str) -> str:
    """Return the filename suffix for a recognized water-heater station."""
    match = STATION_HOSTNAME.fullmatch(hostname.strip())
    if match is None:
        raise ValueError(
            f"hostname {hostname!r} is not a recognized WH-station<number> name"
        )
    return f"WH_{int(match.group(1))}"


def editor_actions() -> list[dict[str, Any]]:
    """Describe every action the editor offers, with its event type and fields."""
    actions = [
        {
            "action": action,
            "event_type": "cta",
            "expected_operational_states": list(EXPECTED_STATES_BY_ACTION.get(action, ())),
            "fields": list(CTA_ACTION_FIELDS.get(action, DEFAULT_CTA_ACTION_FIELDS)),
        }
        for action in CTA_ACTION_CODES
    ]
    actions.extend(
        [
            {
                "action": "water_draw",
                "event_type": "water_draw",
                "expected_operational_states": [],
                "fields": list(WATER_DRAW_FIELDS),
            },
            {
                "action": "end",
                "event_type": "test",
                "expected_operational_states": [],
                "fields": [],
            },
        ]
    )
    return actions


def _advanced_efficiency_choices() -> list[dict[str, Any]]:
    """Advanced Load Up efficiency levels 0-10 with their labels."""
    return [
        {"value": 0, "label": "0 — Off"},
        {"value": 1, "label": "1 — Least energy efficient"},
        *(
            {"value": value, "label": str(value)}
            for value in range(2, 9)
        ),
        {"value": 9, "label": "9 — Most energy efficient"},
        {"value": 10, "label": "10 — Vacation mode (optional SGD support)"},
    ]


def editor_metadata(
    hostname: str | None = None, *, refresh_public_equipment: bool = True
) -> dict[str, Any]:
    """Describe editor choices from the same definitions used by Python.

    Args:
        hostname: Station identity; defaults to this machine's hostname.
        refresh_public_equipment: Passed to load_station_equipment.
    """
    resolved_hostname = hostname or socket.gethostname()
    is_station = STATION_HOSTNAME.fullmatch(resolved_hostname.strip()) is not None
    equipment = None
    equipment_error = None
    if is_station:
        try:
            equipment = load_station_equipment(
                resolved_hostname, refresh_public=refresh_public_equipment
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            equipment_error = str(exc)
    return {
        "hostname": resolved_hostname,
        "station_suffix": station_suffix_from_hostname(resolved_hostname) if is_station else "",
        "equipment": equipment,
        "equipment_error": equipment_error,
        "actions": editor_actions(),
        "advanced_units": list(ADVANCED_UNIT_CODES),
        "advanced_efficiencies": _advanced_efficiency_choices(),
    }
