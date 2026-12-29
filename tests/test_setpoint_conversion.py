import unittest

from software.station.equipment_metadata import convert_setpoint_f, event_setpoint_f


class SetpointConversionTests(unittest.TestCase):
    celsius = {"setpoint_conversion": {"supported": True, "unit": "C", "divisor": 100, "offset": 0}}
    fahrenheit = {"setpoint_conversion": {"supported": True, "unit": "F", "divisor": 1, "offset": -18}}

    def test_heater_conversions_keep_precision(self):
        self.assertEqual(convert_setpoint_f(143, "F", self.fahrenheit), 125)
        for raw, expected in [("5160", 124.88), ("6600", 150.8), ("4200", 107.6), ("1600", 60.8)]:
            self.assertAlmostEqual(convert_setpoint_f(raw, "C", self.celsius), expected)
        custom = {"setpoint_conversion": dict(self.celsius["setpoint_conversion"], offset=-1)}
        self.assertAlmostEqual(convert_setpoint_f(5160, "C", custom), 123.08)

    def test_unavailable_does_not_use_baseline(self):
        for equipment in ({}, {"setpoint_conversion": {"supported": False}}):
            self.assertIsNone(convert_setpoint_f(125, "F", dict(equipment, temperature_setpoint_f=125)))
        for raw in (None, "", "bad", "nan", "inf", True):
            self.assertIsNone(convert_setpoint_f(raw, "C", self.celsius))

    def test_mismatch_warns_and_skips(self):
        with self.assertWarnsRegex(UserWarning, "reported unit 'F', expected 'C'"):
            self.assertIsNone(convert_setpoint_f("5160", "F", self.celsius))

    def test_only_successful_completions_are_used(self):
        row = dict(command="get_setpoints", event="query_completed", result="success",
                   setpoint1_raw="5160", setpoint_unit="C")
        self.assertAlmostEqual(event_setpoint_f(row, self.celsius), 124.88)
        self.assertEqual(row["setpoint1_raw"], "5160")
        for change in (dict(event="intermediate_response"), dict(result="nak"), dict(command="other")):
            self.assertIsNone(event_setpoint_f(dict(row, **change), self.celsius))
