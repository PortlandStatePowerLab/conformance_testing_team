import csv
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from software.helpers.sensor_conversion import (
    NOMINAL_SENSOR_CONFIG,
    counts_to_voltage,
)
from software.sensors import SensorSnapshot
from software.monitoring.water_draw_monitor import (
    EXIT_SUCCESS,
    build_parser,
    integrate_volume_gallons,
    run_draw,
    temperature_arm_threshold_f,
    validate_draw_arguments,
)


class WaterDrawTests(unittest.TestCase):
    def test_temp_drop_arms_then_requires_twenty_consecutive_low_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draw.csv"
            args = build_parser().parse_args([
                "--event-id", "draw_1", "--draw-type", "temp_drop",
                "--temp-set-f", "125", "--temp-drop-f", "15",
                "--max-run-minutes", "60", "--output-csv", str(output),
                "--enable-output",
            ])
            valve = Mock()
            base = dict(
                hot_raw_counts=100, cold_raw_counts=200, flow_raw_counts=300,
                ambient_raw_counts=400, hot_temp_c=50.0, cold_temp_c=20.0,
                cold_temp_f=68.0, ambient_temp_c=22.0, ambient_temp_f=71.6,
                flow_gpm=1.0,
            )
            temperatures = (
                [75.0, 110.0, 110.1]
                + [109.0] * 19
                + [111.0]
                + [110.00000000000006] * 20
            )
            snapshots = [SensorSnapshot(hot_temp_f=value, **base) for value in temperatures]
            sensor_reader = Mock()
            sensor_reader.get_sensor_snapshot.side_effect = [snapshots[0], *snapshots]
            session = SimpleNamespace(reader=sensor_reader, close=Mock())
            times = [0.0] + [index * 0.5 for index in range(1, len(snapshots) + 1)] + [30.0]
            with (
                patch("software.monitoring.water_draw_monitor.build_gpio_valve", return_value=valve),
                patch("software.monitoring.water_draw_monitor.build_station_sensor_session", return_value=session),
                patch("software.monitoring.water_draw_monitor.time.monotonic", side_effect=times),
            ):
                stop_event = Mock()
                stop_event.is_set.return_value = False
                result = run_draw(args, stop_event)
            self.assertEqual(result, EXIT_SUCCESS)
            with output.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[-1]["stop_reason"], "temperature_threshold_reached")
            self.assertEqual(len([row for row in rows if row["status"] == "drawing"]), len(snapshots))

    def run_peak_draw(self, temperatures, rule_arguments=("--stop-rule", "peak", "--temp-set-f", "125", "--temp-drop-f", "15")):
        """Run a peak-rule Temp Drop draw with 0.5 s samples; return (result, drawing rows, stopped record)."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draw.csv"
            args = build_parser().parse_args([
                "--event-id", "draw_2", "--draw-type", "temp_drop", *rule_arguments,
                "--max-run-minutes", "60", "--output-csv", str(output), "--enable-output",
            ])
            base = dict(
                hot_raw_counts=100, cold_raw_counts=200, flow_raw_counts=300,
                ambient_raw_counts=400, hot_temp_c=50.0, cold_temp_c=20.0,
                cold_temp_f=68.0, ambient_temp_c=22.0, ambient_temp_f=71.6, flow_gpm=3.0,
            )
            snapshots = [SensorSnapshot(hot_temp_f=value, **base) for value in temperatures]
            sensor_reader = Mock()
            sensor_reader.get_sensor_snapshot.side_effect = [snapshots[0], *snapshots]
            session = SimpleNamespace(reader=sensor_reader, close=Mock())
            times = [0.0] + [index * 0.5 for index in range(1, len(snapshots) + 1)] + [999.0]
            output_lines = io.StringIO()
            with (
                patch("software.monitoring.water_draw_monitor.build_gpio_valve", return_value=Mock()),
                patch("software.monitoring.water_draw_monitor.build_station_sensor_session", return_value=session),
                patch("software.monitoring.water_draw_monitor.time.monotonic", side_effect=times),
                redirect_stdout(output_lines),
            ):
                stop_event = Mock()
                stop_event.is_set.return_value = False
                result = run_draw(args, stop_event)
            with output.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        stopped = next(
            json.loads(line.split(" ", 1)[1]) for line in output_lines.getvalue().splitlines()
            if line.startswith("WATER_DRAW_STOPPED ")
        )
        return result, [row for row in rows if row["status"] == "drawing"], stopped

    def test_peak_rule_stops_fifteen_below_the_draws_own_peak(self):
        # Samples 1-29 are before 15 s (a 125 F spike there is ignored); peak 118 F;
        # 109 F would have stopped the setpoint rule (110 F) but is above 118 - 15.
        temperatures = [100.0, 125.0] + [100.0] * 27 + [118.0] * 10 + [109.0] * 20 + [103.0] * 20
        result, drawing, stopped = self.run_peak_draw(temperatures)
        self.assertEqual(result, EXIT_SUCCESS)
        self.assertEqual(len(drawing), len(temperatures) - 19)
        self.assertEqual(stopped["stop_reason"], "temperature_threshold_reached")
        self.assertEqual(stopped["peak_hot_temp_f"], 118.0)
        self.assertEqual(stopped["stop_temp_f"], 103.0)

    def test_peak_rule_stops_when_peak_is_below_setpoint_threshold(self):
        # The setpoint rule never arms below 110.1 F and would run to Max time.
        temperatures = [90.0] * 29 + [108.0] * 10 + [93.0] * 20
        result, drawing, stopped = self.run_peak_draw(temperatures)
        self.assertEqual(result, EXIT_SUCCESS)
        self.assertEqual(stopped["stop_reason"], "temperature_threshold_reached")
        self.assertEqual(stopped["stop_temp_f"], 93.0)
        self.assertEqual(len(drawing), len(temperatures) - 19)

    def test_peak_interval_and_final_credit_do_not_set_the_stop_temperature(self):
        arguments = ("--stop-rule", "peak", "--temp-set-f", "125", "--temp-drop-f", "15")
        # The 140 F reading between 15 and 20 s does not alter the reference.
        temperatures = [110.0] * 30 + [140.0] + [110.0] * 8 + [120.0] * 10 + [105.0] * 16
        result, drawing, stopped = self.run_peak_draw(temperatures, arguments + ("--credit-cutoff-f", "145"))
        self.assertEqual(result, EXIT_SUCCESS)
        self.assertEqual(len(drawing), 60)
        self.assertEqual(stopped["stop_temp_f"], 105.0)
        self.assertFalse(stopped["exceeded_cutoff_in_min_run"])
        # Crossing the previous threshold cannot stop the draw above its own cutoff.
        temperatures = [120.0] * 40 + [109.0] * 30 + [105.0]
        _, drawing, stopped = self.run_peak_draw(temperatures, arguments + ("--credit-cutoff-f", "110"))
        self.assertEqual(len(drawing), 71)
        self.assertTrue(stopped["exceeded_cutoff_in_min_run"])

    CUTOFF_ARGUMENTS = ("--stop-rule", "cutoff", "--stop-temp-f", "103.5")

    def test_cutoff_rule_runs_thirty_seconds_then_stops_at_first_reading_at_cutoff(self):
        # Samples 1-59 are before 30 s; the 100 F dip there does not stop the draw.
        temperatures = [100.0] * 5 + [110.0] * 54 + [104.0] * 6 + [103.5] + [110.0] * 10
        result, drawing, stopped = self.run_peak_draw(temperatures, self.CUTOFF_ARGUMENTS)
        self.assertEqual(result, EXIT_SUCCESS)
        self.assertEqual(len(drawing), 66)
        self.assertEqual(stopped["stop_reason"], "temperature_threshold_reached")
        self.assertEqual(stopped["stop_temp_f"], 103.5)
        self.assertIs(stopped["exceeded_cutoff_in_min_run"], True)

    def test_cutoff_rule_without_exceeding_cutoff_in_thirty_seconds_gets_zero_credit(self):
        temperatures = [103.0] * 59 + [104.0] * 5 + [102.0] * 5
        result, drawing, stopped = self.run_peak_draw(temperatures, self.CUTOFF_ARGUMENTS)
        self.assertEqual(result, EXIT_SUCCESS)
        # Readings above the cut-off after 30 s do not earn credit; 102 F stops the draw.
        self.assertEqual(len(drawing), 65)
        self.assertIs(stopped["exceeded_cutoff_in_min_run"], False)

    def test_cutoff_rule_requires_stop_temperature_and_temp_drop_draw(self):
        for arguments in (
            ["--draw-type", "temp_drop", "--stop-rule", "cutoff"],
            ["--draw-type", "volume", "--target-gal", "1", "--stop-rule", "cutoff", "--stop-temp-f", "100"],
            ["--draw-type", "temp_drop", "--temp-set-f", "125", "--temp-drop-f", "15", "--stop-temp-f", "100"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                validate_draw_arguments(build_parser().parse_args(["--event-id", "draw_1", *arguments]))

    def test_peak_rule_requires_temp_drop(self):
        args = build_parser().parse_args([
            "--event-id", "draw_1", "--draw-type", "volume", "--target-gal", "1", "--stop-rule", "peak",
        ])
        with self.assertRaises(ValueError):
            validate_draw_arguments(args)

    def test_nominal_flow_integration(self):
        self.assertAlmostEqual(integrate_volume_gallons(3.0, 0.5), 0.025)

    def test_arm_temperature_is_one_tenth_above_stop_temperature(self):
        self.assertAlmostEqual(temperature_arm_threshold_f(125.0, 5.0), 120.1)
        self.assertAlmostEqual(temperature_arm_threshold_f(125.0, 10.0), 115.1)
        self.assertAlmostEqual(temperature_arm_threshold_f(125.0, 15.0), 110.1)

    def test_adc_conversion_uses_4096_code_divisor(self):
        self.assertAlmostEqual(
            counts_to_voltage(2048, NOMINAL_SENSOR_CONFIG), 2.048
        )

    def test_default_sample_interval_is_half_second(self):
        args = build_parser().parse_args(
            ["--event-id", "draw_1", "--target-gal", "1"]
        )
        self.assertEqual(args.sample_interval_seconds, 0.5)

    def test_dry_run_writes_csv_without_hardware(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draw.csv"
            args = build_parser().parse_args(
                [
                    "--event-id",
                    "draw_1",
                    "--target-gal",
                    "1",
                    "--output-csv",
                    str(output),
                ]
            )
            result = run_draw(args, threading.Event())
            self.assertEqual(result, EXIT_SUCCESS)
            with output.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "dry_run")
            self.assertEqual(rows[0]["valve_state"], "not_configured")

    def test_enabled_draw_uses_valve_package_and_cleans_hardware(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "draw.csv"
            args = build_parser().parse_args(
                [
                    "--event-id",
                    "draw_1",
                    "--target-gal",
                    "1",
                    "--output-csv",
                    str(output),
                    "--enable-output",
                ]
            )
            stop_event = threading.Event()
            valve = Mock()
            sensor_reader = Mock()
            sensor_session = SimpleNamespace(
                reader=sensor_reader,
                close=Mock(),
            )
            snapshot = SensorSnapshot(
                hot_raw_counts=100,
                cold_raw_counts=200,
                flow_raw_counts=300,
                ambient_raw_counts=400,
                hot_temp_c=50.0,
                hot_temp_f=122.0,
                cold_temp_c=20.0,
                cold_temp_f=68.0,
                ambient_temp_c=22.0,
                ambient_temp_f=71.6,
                flow_gpm=1.0,
            )

            with (
                patch(
                    "software.monitoring.water_draw_monitor.build_gpio_valve",
                    return_value=valve,
                ) as build_valve,
                patch(
                    "software.monitoring.water_draw_monitor.build_station_sensor_session",
                    return_value=sensor_session,
                ) as build_sensors,
                patch(
                    "software.monitoring.water_draw_monitor.time.monotonic",
                    side_effect=[0.0, 60.0, 60.0],
                ),
            ):
                sensor_reader.get_sensor_snapshot.return_value = snapshot
                result = run_draw(args, stop_event)

            self.assertEqual(result, EXIT_SUCCESS)
            build_valve.assert_called_once_with()
            build_sensors.assert_called_once()
            self.assertEqual(sensor_reader.get_sensor_snapshot.call_count, 2)
            valve.open.assert_called_once_with()
            valve.cleanup.assert_called_once_with()
            sensor_session.close.assert_called_once_with()
            with output.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["flow_gpm"], "1.000000")
            self.assertEqual(rows[0]["hot_temp_c"], "50.00")
            self.assertEqual(rows[0]["hot_temp_f"], "122.00")
            self.assertEqual(rows[0]["cold_temp_c"], "20.00")
            self.assertEqual(rows[0]["cold_temp_f"], "68.00")
            self.assertEqual(rows[0]["ambient_temp_c"], "22.00")
            self.assertEqual(rows[0]["ambient_temp_f"], "71.60")
            self.assertEqual(rows[-1]["stop_reason"], "target_reached")


if __name__ == "__main__":
    unittest.main()
