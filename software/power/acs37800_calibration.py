"""Load, save, and interactively capture ACS37800 power calibration.

Calibration is stored per station in ``<calibration dir>/<hostname>.json``
under its ``power`` section; see ``calibrate`` for the guided procedure.
Register reads and unit conversion live in ``acs37800_driver``.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from software.calibration_tools.calibration_backup import replace_station_backup
from software.power.acs37800_driver import read_raw_measurement_values


def _get_default_calibration() -> dict[str, Any]:
    """Return an uncalibrated power section (no scales, zero offsets)."""
    return {
        "equipment_id": None,
        # scales convert (raw - offset) -> engineering units
        "vrms_scale": None,     # V per code
        "irms_scale": None,     # A per code
        # offsets are captured raw baselines
        "vrms_offset": 0,       # VRMS_raw at 0V (mains/transformer off but chip powered)
        "irms_offset": 0,       # IRMS_raw at 0A through sensor, not standby load
        # human-readable engineering offsets
        "vrms_offset_volts": 0.0,
        "irms_offset_amps": 0.0,
        # saved metadata
        "last_cal_time": None,
        "line_vrms_used": None,
        "clamp_irms_used": None
    }

POWER_CALIBRATION_KEYS = frozenset(_get_default_calibration())

REQUIRED_POWER_CALIBRATION_KEYS = frozenset(
    ("vrms_scale", "irms_scale", "vrms_offset", "irms_offset")
)
# Coefficients copied from a captured calibration; the heater ID is resolved
# separately from the equipment record.
POWER_COEFFICIENT_KEYS = POWER_CALIBRATION_KEYS - {"equipment_id"}

I2C_FAILURE_MESSAGE = "I2C read failed. Check wiring/address."
# A scale capture must move the reading at least this far from its offset.
MINIMUM_SCALE_SPAN_CODES = 10
CONFIRM_ANSWERS = frozenset({"y", "yes"})
BACKUP_TIMESTAMP_FORMAT = "%Y_%m_%d_%H%M%S_%f"

def _power_section(document):
    """Return nested power data, with backward compatibility for flat files."""
    if not isinstance(document, dict):
        return None
    nested = document.get("power")
    if isinstance(nested, dict):
        return nested
    if REQUIRED_POWER_CALIBRATION_KEYS.issubset(document):
        return {
            key: document[key]
            for key in POWER_CALIBRATION_KEYS
            if key in document
        }
    return None

def _equipment_identity(calibration_directory, hostname: str) -> Optional[str]:
    """Return the station's configured heater ID (private record first), if any."""
    saved_data = Path(calibration_directory).parent
    equipment_path = saved_data / "private" / "equipment" / f"{hostname}.json"
    if not equipment_path.is_file():
        equipment_path = saved_data / "equipment" / f"{hostname}.json"
    if not equipment_path.is_file():
        return None
    equipment = json.loads(equipment_path.read_text(encoding="utf-8"))
    if not isinstance(equipment, dict):
        return None
    identity = equipment.get("equipment_id")
    return identity if isinstance(identity, str) and identity.strip() else None

def _calibration_path(calibration_dir, host_name: str) -> Path:
    return Path(calibration_dir) / f"{host_name}.json"


def get_calibration_from_JSON(calibration_dir, output_folder) -> dict[str, Any]:
    """Load calibration settings for the current Pi from disk.

    Reads ``<calibration_dir>/<hostname>.json``. Missing, unreadable or
    incomplete files yield the uncalibrated defaults. ``output_folder`` is
    unused and kept for call compatibility.
    """
    calibration = _get_default_calibration()
    host_name = socket.gethostname()
    calibration_file = os.path.join(calibration_dir, f"{host_name}.json")

    if not os.path.exists(calibration_file):
        return calibration

    try:
        with open(calibration_file, "r", encoding="utf-8") as f:
            loaded_data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Warning: could not load calibration file {calibration_file}: {exc}")
        return calibration

    power = _power_section(loaded_data)
    if power is not None and REQUIRED_POWER_CALIBRATION_KEYS.issubset(power):
        calibration.update(power)
    return calibration


def _load_station_document(calibration_file: Path) -> dict[str, Any]:
    """Return the station calibration document, or {} when the file is absent."""
    document: Any = {}
    if calibration_file.is_file():
        document = json.loads(calibration_file.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("station calibration JSON must contain an object")
    if "power" in document and not isinstance(document["power"], dict):
        raise ValueError("power calibration must contain an object")
    return document


def _merge_power_section(
    document: dict[str, Any],
    calibration: dict[str, Any],
    equipment_id: Optional[str],
) -> dict[str, Any]:
    """Return ``document`` with the new coefficients merged into its power section."""
    # Start with the saved section: rebuilding it from the coefficient allowlist
    # would discard sensor details and metadata added by other tools.
    power = dict(_power_section(document) or {})
    power.update({
        key: calibration[key]
        for key in POWER_COEFFICIENT_KEYS
        if key in calibration
    })
    if calibration.get("equipment_id"):
        power["equipment_id"] = calibration["equipment_id"]
    if equipment_id is not None:
        power["equipment_id"] = equipment_id
        document["equipment_id"] = equipment_id

    # Migrate only legacy top-level coefficients; keep the document-level ID.
    if "power" not in document:
        for key in POWER_COEFFICIENT_KEYS:
            document.pop(key, None)
    document["power"] = power
    return document


def _write_json_atomically(path: Path, document: dict[str, Any]) -> None:
    """Write ``document`` to a temporary file, verify it parses, then replace ``path``."""
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(document, handle, indent=2)
            handle.write("\n")
            handle.flush()
        json.loads(temporary_path.read_text(encoding="utf-8"))
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def set_calibration(calibration, calibration_dir, output_folder, hostname=None) -> None:
    """Persist calibration settings to disk for the current Pi.

    Merge updated power coefficients into the per-host record, retaining sensor
    metadata, other sections, and unrelated top-level fields. Legacy water-heater
    identity fields are still removed from the public record. The previous file
    is kept as the single ``<host>_<timestamp>.json.save`` backup.
    """
    del output_folder
    os.makedirs(calibration_dir, exist_ok=True)
    host_name = hostname or socket.gethostname()
    calibration_file = _calibration_path(calibration_dir, host_name)
    document = _merge_power_section(
        _load_station_document(calibration_file),
        calibration,
        _equipment_identity(calibration_dir, host_name),
    )
    from software.station.calibration_metadata import sanitize_station_calibration

    document = sanitize_station_calibration(document)

    if calibration_file.is_file():
        backup_timestamp = datetime.now().strftime(BACKUP_TIMESTAMP_FORMAT)
        backup = calibration_file.with_name(
            f"{calibration_file.stem}_{backup_timestamp}.json.save"
        )
        replace_station_backup(calibration_file, backup)

    _write_json_atomically(calibration_file, document)


@dataclass(frozen=True)
class _Channel:
    """Calibration keys and labels for one RMS channel (voltage or current)."""

    raw_field: str        # key in read_raw_measurement_values()
    label: str            # VRMS / IRMS in operator messages
    unit: str             # V / A
    offset_key: str
    scale_key: str
    engineering_offset_key: str
    used_key: str         # the true reference value entered by the operator


VOLTAGE_CHANNEL = _Channel(
    "voltage_rms_raw", "VRMS", "V",
    "vrms_offset", "vrms_scale", "vrms_offset_volts", "line_vrms_used",
)
CURRENT_CHANNEL = _Channel(
    "current_rms_raw", "IRMS", "A",
    "irms_offset", "irms_scale", "irms_offset_amps", "clamp_irms_used",
)


def _confirm_equipment_change(calibration_dir, host_name: str) -> bool:
    """Ask before recalibrating a power section saved for a different heater."""
    current_id = _equipment_identity(calibration_dir, host_name)
    calibration_path = _calibration_path(calibration_dir, host_name)
    if current_id is None or not calibration_path.is_file():
        return True
    document = json.loads(calibration_path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("station calibration JSON must contain an object")
    old_power = _power_section(document)
    if old_power is None:
        return True
    previous_id = old_power.get("equipment_id") or document.get("equipment_id")
    if previous_id == current_id:
        return True
    print("WARNING: Existing power calibration is associated with "
          "a different heater or has no equipment ID.")
    print(f"Existing power equipment ID: {previous_id or 'not recorded'}")
    print(f"Currently configured heater ID: {current_id}")
    proceed = input(
        "Continue recalibrating for the currently configured heater? [y/N]: "
    ).strip().lower()
    if proceed not in CONFIRM_ANSWERS:
        print("Calibration cancelled; the saved calibration was not changed.")
        return False
    return True


def _print_procedure_overview() -> None:
    print("\n=== Calibration (system-noise offset) ===")
    print("NOTE: Your chip is powered by separate supply.")
    print("We will capture TWO baselines:")
    print("  A) VRMS offset at 0V (mains/transformer OFF, chip still powered)")
    print("  B) IRMS offset at 0A through the sensor (no standby/fan/control-board current)")
    print("Then we capture two scales (240V and clamp current).\n")


def _read_raw_code(bus, channel: _Channel) -> Optional[int]:
    """Read one raw RMS code, reporting an I2C failure to the operator."""
    values = read_raw_measurement_values(bus)
    if values is None:
        print(I2C_FAILURE_MESSAGE)
        return None
    return int(values[channel.raw_field])


def _capture_offset(bus, calibration: dict[str, Any], channel: _Channel, prompt: str) -> bool:
    """Capture the channel's zero baseline into ``calibration``."""
    input(prompt)
    raw_code = _read_raw_code(bus, channel)
    if raw_code is None:
        return False
    calibration[channel.offset_key] = raw_code
    if calibration.get(channel.scale_key) is not None:
        calibration[channel.engineering_offset_key] = (
            float(calibration[channel.offset_key]) * float(calibration[channel.scale_key])
        )
    else:
        calibration[channel.engineering_offset_key] = 0.0
    print(f"Captured {channel.label} offset = {calibration[channel.offset_key]} raw codes")
    return True


def _capture_scale(
    bus,
    calibration: dict[str, Any],
    channel: _Channel,
    *,
    value_prompt: str,
    capture_prompt: str,
    too_small_message: str,
) -> bool:
    """Ask for the true reference value, read the chip and derive the scale."""
    true_value = float(input(value_prompt).strip())
    input(capture_prompt)
    raw_code = _read_raw_code(bus, channel)
    if raw_code is None:
        return False
    difference = float(raw_code - calibration[channel.offset_key])
    if abs(difference) < MINIMUM_SCALE_SPAN_CODES:
        print(too_small_message)
        return False
    calibration[channel.scale_key] = true_value / difference
    calibration[channel.used_key] = true_value
    calibration[channel.engineering_offset_key] = (
        float(calibration[channel.offset_key]) * float(calibration[channel.scale_key])
    )
    print(
        f"{channel.label}_raw={raw_code} => "
        f"{channel.scale_key}={calibration[channel.scale_key]:.10f} {channel.unit}/code"
    )
    return True


def _capture_all(bus, calibration: dict[str, Any]) -> bool:
    """Run steps A-D in order; stop at the first failed step."""
    print("A) VRMS offset (0V): Turn OFF mains/transformer so VINP should be ~0V.")
    if not _capture_offset(
        bus, calibration, VOLTAGE_CHANNEL, "Press Enter to capture VRMS_raw offset (0V)..."
    ):
        return False

    print("\nB) IRMS offset (0A through sensor): keep the chip powered, but make sure the")
    print("   measured conductor has no WH standby, fan, control-board, element, or heat-pump current.")
    print("   This offset is only for sensor/system noise; real standby current should remain measurable.")
    if not _capture_offset(
        bus, calibration, CURRENT_CHANNEL, "Press Enter to capture IRMS_raw system-noise offset..."
    ):
        return False

    print("\nC) Voltage scale: keep mains ON (normal operation).")
    if not _capture_scale(
        bus, calibration, VOLTAGE_CHANNEL,
        value_prompt="Enter the true line voltage in volts (for example, 240): ",
        capture_prompt="Press Enter to capture the voltage reading for scaling...",
        too_small_message="VRMS_raw - vrms_offset is too small. Is mains really ON? Is VINP driven?",
    ):
        return False

    print("\nD) Current scale: turn ON heater so current flows. Use a clamp meter.")
    return _capture_scale(
        bus, calibration, CURRENT_CHANNEL,
        value_prompt="Enter the true load current in amps from the clamp meter (for example, 18.7): ",
        capture_prompt="Press Enter to capture the current reading under load...",
        too_small_message="IRMS_raw - irms_offset is too small. Increase load and try again.",
    )


def calibrate(bus, calibration, calibration_dir, output_folder, hostname=None) -> bool:
    """Perform interactive calibration for voltage and current scaling.

    Prompts the operator to capture the zero-offset values for the sensor at
    0V and 0A, then asks for known true values so it can compute the VRMS and
    IRMS scale factors. The caller's ``calibration`` is never modified.

    Returns:
        True if the new calibration was saved; False if the operator cancelled
        or a measurement failed (the saved file is then unchanged).
    """
    host_name = hostname or socket.gethostname()
    if not _confirm_equipment_change(calibration_dir, host_name):
        return False
    # Work on a copy so cancellation or a failed measurement cannot change the
    # caller's active calibration before the operator confirms saving.
    calibration = dict(calibration)
    _print_procedure_overview()
    if not _capture_all(bus, calibration):
        return False

    calibration["last_cal_time"] = datetime.now().isoformat(timespec="seconds")

    if os.path.exists(os.path.join(calibration_dir, f"{hostname or socket.gethostname()}.json")):
        overwrite = input(
            "Calibration file already exists. Overwrite it? (y/N): "
        ).strip().lower()
        if overwrite not in CONFIRM_ANSWERS:
            print("Calibration was not saved.")
            return False

    set_calibration(calibration, calibration_dir, output_folder, hostname=hostname)
    print(f"\nSaved calibration to: {os.path.join(calibration_dir, f'{host_name}.json')}\n")
    return True
