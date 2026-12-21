"""Station identity and equipment metadata shown by the schedule editor."""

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


def load_station_equipment(
    hostname: str, directory: Path = DEFAULT_EQUIPMENT_DIRECTORY
) -> dict[str, Any]:
    """Load descriptive equipment data selected by the actual Pi hostname."""
    station_suffix_from_hostname(hostname)
    try:
        value = _read_json(directory / f"{hostname}.json")
    except FileNotFoundError as exc:
        raise ValueError(f"equipment information not configured for {hostname}") from exc
    if not isinstance(value, dict):
        raise ValueError("equipment information must be a JSON object")
    missing = sorted(set(EQUIPMENT_FIELDS).difference(value))
    from software.station.equipment_metadata import FHR_ELEMENT_RELEASE_FIELD, fhr_release_on_element_cut_out

    # Optional fields: the setpoint, and whether FHR draws may start at element cut-out.
    extra = sorted(set(value).difference(
        set(EQUIPMENT_FIELDS) | {"temperature_setpoint_f", FHR_ELEMENT_RELEASE_FIELD}
    ))
    if missing or extra:
        raise ValueError(
            f"equipment fields invalid; missing={missing}, unexpected={extra}"
        )
    for field, expected_type in EQUIPMENT_FIELDS.items():
        if not isinstance(value[field], expected_type) or isinstance(value[field], bool):
            expected_name = "number" if isinstance(expected_type, tuple) else expected_type.__name__
            raise ValueError(f"equipment field {field} must be {expected_name}")
    if value["station_id"] != hostname:
        raise ValueError(
            f"equipment station_id {value['station_id']!r} does not match "
            f"Pi hostname {hostname!r}"
        )
    if value["year"] < 1900 or value["capacity_gallons"] <= 0:
        raise ValueError("equipment year and capacity must be positive")
    if "temperature_setpoint_f" in value and (
        isinstance(value["temperature_setpoint_f"], bool)
        or not isinstance(value["temperature_setpoint_f"], (int, float))
        or not math.isfinite(float(value["temperature_setpoint_f"]))
    ):
        raise ValueError("equipment temperature_setpoint_f must be finite")
    fhr_release_on_element_cut_out(value)  # raises unless absent, true, or false
    from software.station.equipment_metadata import generate_public_equipment

    public_directory = (
        directory.parent.parent / "equipment"
        if directory.parent.name == "private"
        else directory.parent / "public_equipment"
    )
    generate_public_equipment(directory / f"{hostname}.json", public_directory)
    return value


def station_suffix_from_hostname(hostname: str) -> str:
    """Return the filename suffix for a recognized water-heater station."""
    match = STATION_HOSTNAME.fullmatch(hostname.strip())
    if match is None:
        raise ValueError(
            f"hostname {hostname!r} is not a recognized WH-station<number> name"
        )
    return f"WH_{int(match.group(1))}"


def editor_metadata(hostname: str | None = None) -> dict[str, Any]:
    """Describe editor choices from the same definitions used by Python."""
    actions = []
    for action in CTA_ACTION_CODES:
        actions.append(
            {
                "action": action,
                "event_type": "cta",
                "expected_operational_states": list(
                    EXPECTED_STATES_BY_ACTION.get(action, ())
                ),
                "fields": (
                    [
                        "event_duration_minutes",
                        "advanced_value",
                        "advanced_units",
                        "advanced_efficiency",
                    ]
                    if action == "advanced_load_up"
                    else [] if action == "outside_communication" else ["event_duration_minutes"]
                ),
            }
        )
    actions.extend(
        [
            {
                "action": "water_draw",
                "event_type": "water_draw",
                "expected_operational_states": [],
                "fields": [
                    "draw_type", "target_volume_gal", "expected_flow_gpm",
                    "temp_drop_f", "max_draw_minutes",
                ],
            },
            {
                "action": "end",
                "event_type": "test",
                "expected_operational_states": [],
                "fields": [],
            },
        ]
    )
    resolved_hostname = hostname or socket.gethostname()
    station_match = STATION_HOSTNAME.fullmatch(resolved_hostname.strip())
    equipment = None
    equipment_error = None
    if station_match:
        try:
            equipment = load_station_equipment(resolved_hostname)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            equipment_error = str(exc)
    return {
        "hostname": resolved_hostname,
        "station_suffix": (
            station_suffix_from_hostname(resolved_hostname) if station_match else ""
        ),
        "equipment": equipment,
        "equipment_error": equipment_error,
        "actions": actions,
        "advanced_units": list(ADVANCED_UNIT_CODES),
        "advanced_efficiencies": [
            {"value": 0, "label": "0 — Off"},
            {"value": 1, "label": "1 — Least energy efficient"},
            *(
                {"value": value, "label": str(value)}
                for value in range(2, 9)
            ),
            {"value": 9, "label": "9 — Most energy efficient"},
            {"value": 10, "label": "10 — Vacation mode (optional SGD support)"},
        ],
    }
