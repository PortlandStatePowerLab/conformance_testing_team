import math
import unittest

from software.monitoring.draw_stop_rules import (
    CutoffStopRule,
    LowFlowTimer,
    PeakStopRule,
    SetpointStopRule,
    StopRule,
    VolumeStopRule,
    build_stop_rule,
)
from software.sensors import SensorSnapshot


def snapshot(hot_temp_f):
    return SensorSnapshot(
        hot_raw_counts=0, cold_raw_counts=0, flow_raw_counts=0, ambient_raw_counts=0,
        hot_temp_c=0.0, hot_temp_f=hot_temp_f, cold_temp_c=0.0, cold_temp_f=0.0,
        ambient_temp_c=0.0, ambient_temp_f=0.0, flow_gpm=1.0,
    )


def build(draw_type, stop_rule="setpoint", **overrides):
    values = dict(target_gal=1.0, temp_set_f=125.0, temp_drop_f=15.0, stop_temp_f=100.0)
    values.update(overrides)
    return build_stop_rule(draw_type=draw_type, stop_rule=stop_rule, on_armed=lambda *_: None, **values)


class BuildStopRuleTests(unittest.TestCase):
    def test_each_draw_type_gets_its_rule(self):
        self.assertIsInstance(build("volume"), VolumeStopRule)
        self.assertIs(type(build("cut_in")), StopRule)
        self.assertIsInstance(build("temp_drop"), SetpointStopRule)
        self.assertIsInstance(build("temp_drop", "peak"), PeakStopRule)
        self.assertIsInstance(build("temp_drop", "cutoff"), CutoffStopRule)

    def test_only_temperature_rules_tolerate_sensor_errors(self):
        self.assertFalse(build("volume").tolerates_sensor_errors)
        self.assertFalse(build("cut_in").tolerates_sensor_errors)
        self.assertTrue(build("temp_drop").tolerates_sensor_errors)

    def test_ready_stop_temperature(self):
        self.assertEqual(build("temp_drop").ready_stop_temp_f(), 110.0)
        self.assertIsNone(build("temp_drop", "peak").ready_stop_temp_f())
        self.assertEqual(build("temp_drop", "cutoff").ready_stop_temp_f(), 100.0)
        self.assertIsNone(build("volume").ready_stop_temp_f())


class TemperatureRuleTests(unittest.TestCase):
    def test_setpoint_rule_announces_arming_once(self):
        armed = []
        rule = SetpointStopRule(125.0, 15.0, lambda hot, arm: armed.append((hot, arm)))
        for temperature in (111.0, 112.0, 109.0):
            rule.observe(snapshot(temperature), 1.0)
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0][0], 111.0)
        self.assertAlmostEqual(armed[0][1], 110.1)
        self.assertEqual(rule.stop_temp_count, 1)

    def test_non_finite_reading_counts_invalid_and_finite_resets(self):
        rule = PeakStopRule(15.0)
        for _ in range(19):
            rule.observe(snapshot(math.nan), 20.0)
        self.assertFalse(rule.sensor_unavailable)
        rule.observe(snapshot(120.0), 20.0)
        self.assertEqual(rule.invalid_temp_count, 0)
        self.assertEqual(rule.peak_hot_temp_f, 120.0)


class LowFlowTimerTests(unittest.TestCase):
    def test_times_out_after_continuous_low_flow(self):
        timer = LowFlowTimer(0.05, 20.0)
        self.assertFalse(timer.update(0.0, 0.0))
        self.assertFalse(timer.update(0.0, 19.9))
        self.assertTrue(timer.update(0.0, 20.0))

    def test_normal_or_nan_flow_resets_the_timer(self):
        for reset_flow in (1.0, math.nan):
            with self.subTest(reset_flow=reset_flow):
                timer = LowFlowTimer(0.05, 20.0)
                timer.update(0.0, 0.0)
                timer.update(reset_flow, 10.0)
                self.assertFalse(timer.update(0.0, 20.0))
                self.assertFalse(timer.update(0.0, 39.0))
                self.assertTrue(timer.update(0.0, 40.0))


if __name__ == "__main__":
    unittest.main()
