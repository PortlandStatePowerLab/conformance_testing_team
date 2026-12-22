"""Load and validate optional WH1 sensor-conversion overrides.

A configuration JSON may override electrical values and sensor ranges; any
field it omits keeps its nominal value from ``sensor_conversion_math``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from software.sensors.sensor_conversion_math import (
    NOMINAL_SENSOR_CONFIG,
    SensorConversionConfig,
)

# Overridable fields per JSON section, in the order they are validated.
ELECTRICAL_FIELDS = ("adc_reference_voltage_v", "shunt_ohms")
SENSOR_RANGE_FIELDS = (
    "temperature_min_c",
    "temperature_max_c",
    "flow_min_gpm",
    "flow_max_gpm",
)


def load_sensor_configuration(
    configuration_path: Path | None,
) -> SensorConversionConfig:
    """Load optional station configuration overrides onto nominal values.

    Raises:
        FileNotFoundError: if an explicit path does not exist.
        ValueError: if the document or a section is not a JSON object, or a
            value is not a number.
    """
    if configuration_path is None:
        return NOMINAL_SENSOR_CONFIG

    if not configuration_path.exists():
        raise FileNotFoundError(
            f"Sensor configuration file does not exist: {configuration_path}"
        )

    configuration_data = json.loads(
        configuration_path.read_text(encoding="utf-8")
    )
    if not isinstance(configuration_data, dict):
        raise ValueError("sensor configuration data must be a JSON object")

    electrical_overrides = configuration_data.get("electrical", {})
    sensor_overrides = configuration_data.get("sensor_ranges", {})

    if not isinstance(electrical_overrides, dict):
        raise ValueError("electrical configuration data must be a JSON object")
    if not isinstance(sensor_overrides, dict):
        raise ValueError("sensor_ranges configuration data must be a JSON object")

    overrides = {
        field: float(section.get(field, getattr(NOMINAL_SENSOR_CONFIG, field)))
        for section, fields in (
            (electrical_overrides, ELECTRICAL_FIELDS),
            (sensor_overrides, SENSOR_RANGE_FIELDS),
        )
        for field in fields
    }
    return replace(NOMINAL_SENSOR_CONFIG, **overrides)


# Backward-compatible name for callers that adopted the earlier terminology.
load_sensor_conversion_config = load_sensor_configuration
