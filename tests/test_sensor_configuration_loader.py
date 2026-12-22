import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from software.sensors.sensor_configuration_loader import (
    load_sensor_configuration,
    load_sensor_conversion_config,
)
from software.sensors.sensor_conversion_math import NOMINAL_SENSOR_CONFIG


class SensorConfigurationLoaderTests(unittest.TestCase):
    def write(self, document):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "sensors.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_no_path_returns_nominal(self):
        self.assertIs(load_sensor_configuration(None), NOMINAL_SENSOR_CONFIG)
        self.assertIs(load_sensor_conversion_config, load_sensor_configuration)

    def test_missing_file_is_an_error(self):
        with self.assertRaisesRegex(FileNotFoundError, "does not exist"):
            load_sensor_configuration(Path("/nonexistent/sensors.json"))

    def test_overrides_replace_only_named_fields(self):
        path = self.write({
            "electrical": {"shunt_ohms": "250", "adc_reference_voltage_v": 4},
            "sensor_ranges": {"temperature_max_c": 120, "flow_min_gpm": 0.5},
            "ignored": True,
        })
        self.assertEqual(
            load_sensor_configuration(path),
            replace(
                NOMINAL_SENSOR_CONFIG,
                shunt_ohms=250.0, adc_reference_voltage_v=4.0,
                temperature_max_c=120.0, flow_min_gpm=0.5,
            ),
        )
        self.assertEqual(load_sensor_configuration(self.write({})), NOMINAL_SENSOR_CONFIG)

    def test_malformed_documents_are_rejected(self):
        for document, message in (
            ([], "sensor configuration data must be a JSON object"),
            ({"electrical": []}, "electrical configuration data must be a JSON object"),
            ({"sensor_ranges": 3}, "sensor_ranges configuration data must be a JSON object"),
        ):
            with self.subTest(document=document), self.assertRaisesRegex(ValueError, message):
                load_sensor_configuration(self.write(document))

    def test_first_bad_value_in_field_order_raises(self):
        path = self.write({"electrical": {"shunt_ohms": "x"}, "sensor_ranges": {"flow_max_gpm": None}})
        with self.assertRaisesRegex(ValueError, "could not convert string to float: 'x'"):
            load_sensor_configuration(path)
        path = self.write({"sensor_ranges": {"temperature_min_c": [1], "flow_max_gpm": "y"}})
        with self.assertRaises(TypeError):
            load_sensor_configuration(path)


if __name__ == "__main__":
    unittest.main()
