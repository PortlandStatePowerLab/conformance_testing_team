"""Load, save, and interactively capture ACS37800 power calibration.

Calibration is stored per station in ``<calibration dir>/<hostname>.json``
under its ``power`` section; see ``calibrate`` for the guided procedure.
"""

import json
import os
import socket
import tempfile
from datetime import datetime
from pathlib import Path

from software.calibration_tools.calibration_backup import replace_station_backup
from software.power.acs37800_driver import read_raw_measurement_values


def _get_default_calibration():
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

def _equipment_identity(calibration_directory, hostname):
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

def get_calibration_from_JSON(CALIBRATION_DIR, OUTPUT_FOLDER):
    """Load calibration settings for the current Pi from disk.

    Reads the per-host calibration file from the calibration directory.
    Each Pi has its own file named <hostname>.json.
    """
    calibration = _get_default_calibration()
    host_name = socket.gethostname()
    calibration_file = os.path.join(CALIBRATION_DIR, f"{host_name}.json")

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

    return calibration

def set_calibration(calibration, CALIBRATION_DIR, OUTPUT_FOLDER, hostname=None):
    """Persist calibration settings to disk for the current Pi.

    Merge updated power coefficients into the per-host record, retaining sensor
    metadata, other sections, and unrelated top-level fields. Legacy water-heater
    identity fields are still removed from the public record.
    """
    del OUTPUT_FOLDER
    os.makedirs(CALIBRATION_DIR, exist_ok=True)
    host_name = hostname or socket.gethostname()
    calibration_file = Path(CALIBRATION_DIR) / f"{host_name}.json"
    document = {}
    if calibration_file.is_file():
        document = json.loads(calibration_file.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("station calibration JSON must contain an object")
    if "power" in document and not isinstance(document["power"], dict):
        raise ValueError("power calibration must contain an object")
    # Start with the saved section: rebuilding it from the coefficient allowlist
    # would discard sensor details and metadata added by other tools.
    power = dict(_power_section(document) or {})
    power.update({
        key: calibration[key]
        for key in POWER_CALIBRATION_KEYS - {"equipment_id"}
        if key in calibration
    })
    if calibration.get("equipment_id"):
        power["equipment_id"] = calibration["equipment_id"]
    identity = _equipment_identity(CALIBRATION_DIR, host_name)
    if identity is not None:
        power["equipment_id"] = identity
        document["equipment_id"] = identity

    # Migrate only legacy top-level coefficients; keep the document-level ID.
    if "power" not in document:
        for key in POWER_CALIBRATION_KEYS - {"equipment_id"}:
            document.pop(key, None)
    document["power"] = power
    from software.station.calibration_metadata import sanitize_station_calibration

    document = sanitize_station_calibration(document)

    if calibration_file.is_file():
        backup_timestamp = datetime.now().strftime("%Y_%m_%d_%H%M%S_%f")
        backup = calibration_file.with_name(
            f"{calibration_file.stem}_{backup_timestamp}.json.save"
        )
        replace_station_backup(calibration_file, backup)

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=calibration_file.parent,
            prefix=f".{calibration_file.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(document, handle, indent=2)
            handle.write("\n")
            handle.flush()
        json.loads(temporary_path.read_text(encoding="utf-8"))
        os.replace(temporary_path, calibration_file)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

def calibrate(bus, calibration, CALIBRATION_DIR, OUTPUT_FOLDER, hostname=None):
    """Perform interactive calibration for voltage and current scaling.

    This function prompts the user to capture the zero-offset values for
    the sensor at 0V and 0A, then asks for known true values so it can
    compute the VRMS and IRMS scale factors.
    """
    host_name = hostname or socket.gethostname()
    current_id = _equipment_identity(CALIBRATION_DIR, host_name)
    calibration_path = Path(CALIBRATION_DIR) / f"{host_name}.json"
    if current_id is not None and calibration_path.is_file():
        document = json.loads(calibration_path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("station calibration JSON must contain an object")
        old_power = _power_section(document)
        if old_power is not None:
            previous_id = old_power.get("equipment_id") or document.get("equipment_id")
            if previous_id != current_id:
                print("WARNING: Existing power calibration is associated with "
                      "a different heater or has no equipment ID.")
                print(f"Existing power equipment ID: {previous_id or 'not recorded'}")
                print(f"Currently configured heater ID: {current_id}")
                proceed = input(
                    "Continue recalibrating for the currently configured heater? [y/N]: "
                ).strip().lower()
                if proceed not in {"y", "yes"}:
                    print("Calibration cancelled; the saved calibration was not changed.")
                    return False
    # Work on a copy so cancellation or a failed measurement cannot change the
    # caller's active calibration before the operator confirms saving.
    calibration = dict(calibration)
    print("\n=== Calibration (system-noise offset) ===")
    print("NOTE: Your chip is powered by separate supply.")
    print("We will capture TWO baselines:")
    print("  A) VRMS offset at 0V (mains/transformer OFF, chip still powered)")
    print("  B) IRMS offset at 0A through the sensor (no standby/fan/control-board current)")
    print("Then we capture two scales (240V and clamp current).\n")

    # A) Capture VRMS offset at 0V
    print("A) VRMS offset (0V): Turn OFF mains/transformer so VINP should be ~0V.")
    input("Press Enter to capture VRMS_raw offset (0V)...")
    values = read_raw_measurement_values(bus)
    if values is None:
        print("I2C read failed. Check wiring/address.")
        return False
    calibration["vrms_offset"] = int(values["voltage_rms_raw"])
    if calibration.get("vrms_scale") is not None:
        calibration["vrms_offset_volts"] = float(calibration["vrms_offset"]) * float(calibration["vrms_scale"])
    else:
        calibration["vrms_offset_volts"] = 0.0
    print(f"Captured VRMS offset = {calibration['vrms_offset']} raw codes")

    # B) Capture IRMS offset from system/sensor noise only.
    print("\nB) IRMS offset (0A through sensor): keep the chip powered, but make sure the")
    print("   measured conductor has no WH standby, fan, control-board, element, or heat-pump current.")
    print("   This offset is only for sensor/system noise; real standby current should remain measurable.")
    input("Press Enter to capture IRMS_raw system-noise offset...")
    values = read_raw_measurement_values(bus)
    if values is None:
        print("I2C read failed. Check wiring/address.")
        return False
    calibration["irms_offset"] = int(values["current_rms_raw"])
    if calibration.get("irms_scale") is not None:
        calibration["irms_offset_amps"] = float(calibration["irms_offset"]) * float(calibration["irms_scale"])
    else:
        calibration["irms_offset_amps"] = 0.0
    print(f"Captured IRMS offset = {calibration['irms_offset']} raw codes")

    # Voltage scale
    print("\nC) Voltage scale: keep mains ON (normal operation).")
    true_line_voltage = float(input("Enter the true line voltage in volts (for example, 240): ").strip())
    input("Press Enter to capture the voltage reading for scaling...")
    values = read_raw_measurement_values(bus)
    if values is None:
        print("I2C read failed. Check wiring/address.")
        return False
    raw_voltage_rms = int(values["voltage_rms_raw"])
    voltage_difference = float(raw_voltage_rms - calibration["vrms_offset"])
    if abs(voltage_difference) < 10:
        print("VRMS_raw - vrms_offset is too small. Is mains really ON? Is VINP driven?")
        return False
    calibration["vrms_scale"] = true_line_voltage / voltage_difference
    calibration["line_vrms_used"] = true_line_voltage
    calibration["vrms_offset_volts"] = float(calibration["vrms_offset"]) * float(calibration["vrms_scale"])
    print(f"VRMS_raw={raw_voltage_rms} => vrms_scale={calibration['vrms_scale']:.10f} V/code")

    # Current scale
    print("\nD) Current scale: turn ON heater so current flows. Use a clamp meter.")
    true_load_current = float(input("Enter the true load current in amps from the clamp meter (for example, 18.7): ").strip())
    input("Press Enter to capture the current reading under load...")
    values = read_raw_measurement_values(bus)
    if values is None:
        print("I2C read failed. Check wiring/address.")
        return False
    raw_current_rms = int(values["current_rms_raw"])
    current_difference = float(raw_current_rms - calibration["irms_offset"])
    if abs(current_difference) < 10:
        print("IRMS_raw - irms_offset is too small. Increase load and try again.")
        return False
    calibration["irms_scale"] = true_load_current / current_difference
    calibration["clamp_irms_used"] = true_load_current
    calibration["irms_offset_amps"] = float(calibration["irms_offset"]) * float(calibration["irms_scale"])
    print(f"IRMS_raw={raw_current_rms} => irms_scale={calibration['irms_scale']:.10f} A/code")

    calibration["last_cal_time"] = datetime.now().isoformat(timespec="seconds")

    if os.path.exists(os.path.join(CALIBRATION_DIR, f"{hostname or socket.gethostname()}.json")):
        overwrite = input(
            f"Calibration file already exists. Overwrite it? (y/N): "
        ).strip().lower()
        if overwrite not in {"y", "yes"}:
            print("Calibration was not saved.")
            return False

    set_calibration(calibration, CALIBRATION_DIR, OUTPUT_FOLDER, hostname=hostname)
    print(f"\nSaved calibration to: {os.path.join(CALIBRATION_DIR, f'{host_name}.json')}\n")
    return True
