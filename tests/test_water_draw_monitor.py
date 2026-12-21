import csv
import io
import itertools
import json
import math
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from software.sensors.sensor_conversion_math import (
    NOMINAL_SENSOR_CONFIG,
    adc_counts_to_voltage,
)
from software.sensors import SensorSnapshot
from software.monitoring import water_draw_monitor
from software.monitoring.water_draw_monitor import (
    EXIT_LOW_FLOW,
    EXIT_MAX_RUNTIME,
    EXIT_SENSOR_ERROR,
    EXIT_SUCCESS,
    EXIT_TERMINATED,
    build_parser,
    integrate_volume_gallons,
    run_draw,
    temperature_arm_threshold_f,
    validate_draw_arguments,
)


SNAPSHOT_BASE = dict(
    hot_raw_counts=100, cold_raw_counts=200, flow_raw_counts=300,
    ambient_raw_counts=400, hot_temp_c=50.0, cold_temp_c=20.0,
    cold_temp_f=68.0, ambient_temp_c=22.0, ambient_temp_f=71.6,
)


def make_snapshot(hot_temp_f=120.0, flow_gpm=1.0):
    return SensorSnapshot(hot_temp_f=hot_temp_f, flow_gpm=flow_gpm, **SNAPSHOT_BASE)


class FakeClock:
    """time.monotonic stand-in returning 0.0, 0.5, 1.0, ... on successive calls."""

    def __init__(self, step=0.5):
        self.now = -step
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


def simulate_draw(arguments, readings, *, stop_after_checks=None,
                  valve_cleanup_error=None, session_close_error=None):
    """Run run_draw against fakes; readings are snapshots or exceptions to raise.

    Returns a namespace with result (or raised exception), stdout lines,
    CSV rows, the fake valve and the fake sensor session.
    """
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "draw.csv"
        args = build_parser().parse_args(
            ["--event-id", "draw_1", *arguments, "--output-csv", str(output)]
        )
        valve = Mock()
        if valve_cleanup_error is not None:
            valve.cleanup.side_effect = valve_cleanup_error
        pending = list(readings)

        def next_reading():
            reading = pending.pop(0)
            if isinstance(reading, BaseException):
                raise reading
            return reading

        reader = Mock()
        reader.get_sensor_snapshot.side_effect = next_reading
        session = SimpleNamespace(reader=reader, close=Mock(side_effect=session_close_error))
        stop_event = Mock()
        checks = itertools.count()
        stop_event.is_set.side_effect = lambda: (
            stop_after_checks is not None and next(checks) >= stop_after_checks
        )
        stdout = io.StringIO()
        error = None
        result = None
        with (
            patch.object(water_draw_monitor, "build_gpio_valve", return_value=valve),
            patch.object(water_draw_monitor, "build_station_sensor_session", return_value=session),
            patch.object(water_draw_monitor.time, "monotonic", FakeClock()),
            patch.object(water_draw_monitor, "pacific_timestamp", return_value="TS"),
            redirect_stdout(stdout),
        ):
            try:
                result = run_draw(args, stop_event)
            except BaseException as raised:  # noqa: BLE001 - recorded for assertions
                error = raised
        with output.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    lines = stdout.getvalue().splitlines()
    return SimpleNamespace(
        result=result, error=error, lines=lines, rows=rows, valve=valve,
        session=session, stopped=_protocol_payload(lines, "WATER_DRAW_STOPPED"),
    )


def _protocol_payload(lines, prefix):
    for line in lines:
        if line.startswith(prefix + " "):
            return json.loads(line.split(" ", 1)[1])
    return None


TEMP_DROP_ARGUMENTS = [
    "--draw-type", "temp_drop", "--temp-set-f", "125", "--temp-drop-f", "15",
    "--max-run-minutes", "60", "--enable-output",
]


class WaterDrawCharacterizationTests(unittest.TestCase):
    """Pin stop reasons, exit codes and protocol lines for each draw type."""

    def test_volume_draw_reports_ready_open_and_stopped_lines_verbatim(self):
        outcome = simulate_draw(["--target-gal", "0.1", "--enable-output"], [make_snapshot()] * 20)
        self.assertEqual(outcome.result, EXIT_SUCCESS)
        self.assertEqual(outcome.lines[0], (
            'WATER_DRAW_READY {"event_id": "draw_1", "output_csv": "' + outcome.lines[0].split('"output_csv": "')[1].split('"')[0]
            + '", "timestamp_pacific": "TS", "draw_type": "volume", "temp_set_f": null, '
            '"temp_drop_f": null, "stop_rule": null, "stop_temp_f": null}'
        ))
        self.assertEqual(outcome.lines[1], 'WATER_DRAW_VALVE_OPEN {"event_id": "draw_1", "timestamp_pacific": "TS"}')
        self.assertEqual(outcome.lines[2], (
            'WATER_DRAW_STOPPED {"event_id": "draw_1", "timestamp_pacific": "TS", '
            '"stop_reason": "target_reached", "volume_gal": 0.10833333333333332, '
            '"final_hot_temp_f": 120.0, "peak_hot_temp_f": null, "stop_temp_f": null, '
            '"exceeded_cutoff_in_min_run": null, "exit_code": 0}'
        ))
        self.assertEqual(len(outcome.lines), 3)
        self.assertEqual([row["status"] for row in outcome.rows], ["drawing"] * 13 + ["completed"])
        self.assertEqual(outcome.rows[-1]["valve_state"], "closed")
        self.assertEqual(outcome.rows[-1]["draw_elapsed_seconds"], "7.000")
        self.assertEqual(outcome.rows[-1]["accumulated_volume_gal"], "0.108333")
        self.assertEqual(outcome.rows[0]["target_volume_gal"], "0.1")

    def test_volume_draw_stops_at_max_runtime(self):
        outcome = simulate_draw(
            ["--target-gal", "100", "--max-run-minutes", "0.1", "--enable-output"],
            [make_snapshot()] * 40,
        )
        self.assertEqual(outcome.result, EXIT_MAX_RUNTIME)
        self.assertEqual(outcome.stopped["stop_reason"], "max_runtime")
        self.assertEqual(outcome.rows[-1]["status"], "stopped")
        self.assertEqual(len(outcome.rows), 12)

    def test_low_flow_timeout_stops_draw_after_logging_the_sample(self):
        outcome = simulate_draw(
            ["--target-gal", "10", "--enable-output"],
            [make_snapshot(flow_gpm=1.0)] * 3 + [make_snapshot(flow_gpm=0.01)] * 60,
        )
        self.assertEqual(outcome.result, EXIT_LOW_FLOW)
        self.assertEqual(outcome.stopped["stop_reason"], "low_flow")
        # 3 good samples + 40 low-flow samples; the timer starts at the first one.
        self.assertEqual(len([row for row in outcome.rows if row["status"] == "drawing"]), 43)

    def test_low_flow_timer_resets_when_flow_recovers(self):
        readings = ([make_snapshot(flow_gpm=0.01)] * 5 + [make_snapshot()]) * 10 + [make_snapshot()] * 40
        outcome = simulate_draw(["--target-gal", "0.3", "--enable-output"], readings)
        self.assertEqual(outcome.result, EXIT_SUCCESS)
        self.assertEqual(outcome.stopped["stop_reason"], "target_reached")

    def test_cut_in_draw_runs_until_max_runtime(self):
        outcome = simulate_draw(
            ["--draw-type", "cut_in", "--max-run-minutes", "0.05", "--enable-output"],
            [make_snapshot()] * 20,
        )
        self.assertEqual(outcome.result, EXIT_MAX_RUNTIME)
        self.assertEqual(outcome.stopped["stop_reason"], "max_runtime")

    def test_stop_event_terminates_draw(self):
        outcome = simulate_draw(
            ["--draw-type", "cut_in", "--enable-output"], [make_snapshot()] * 20,
            stop_after_checks=4,
        )
        self.assertEqual(outcome.result, EXIT_TERMINATED)
        self.assertEqual(outcome.stopped["stop_reason"], "terminated")
        self.assertEqual(outcome.rows[-1]["status"], "stopped")
        outcome.valve.cleanup.assert_called_once_with()

    def test_temp_drop_time_limit_is_a_successful_stop(self):
        arguments = TEMP_DROP_ARGUMENTS[:-3] + ["--max-run-minutes", "0.1", "--enable-output"]
        outcome = simulate_draw(arguments, [make_snapshot(100.0)] * 40)
        self.assertEqual(outcome.result, EXIT_SUCCESS)
        self.assertEqual(outcome.stopped["stop_reason"], "time_limit_reached")
        self.assertEqual(outcome.rows[-1]["status"], "completed")

    def test_temp_drop_setpoint_rule_prints_armed_line(self):
        readings = [make_snapshot(75.0), make_snapshot(75.0), make_snapshot(110.1)] + [make_snapshot(109.0)] * 20
        outcome = simulate_draw(TEMP_DROP_ARGUMENTS, readings)
        self.assertEqual(outcome.result, EXIT_SUCCESS)
        self.assertEqual(
            outcome.lines[2],
            'WATER_DRAW_TEMP_ARMED {"event_id": "draw_1", "hot_temp_f": 110.1, "arm_temp_f": 110.1}',
        )
        self.assertEqual(outcome.stopped["stop_reason"], "temperature_threshold_reached")

    def test_temp_drop_sensor_exceptions_stop_after_twenty_invalid_samples(self):
        outcome = simulate_draw(TEMP_DROP_ARGUMENTS, [make_snapshot()] + [RuntimeError("adc")] * 25)
        self.assertEqual(outcome.result, EXIT_SENSOR_ERROR)
        self.assertEqual(outcome.stopped["stop_reason"], "temperature_sensor_unavailable")
        self.assertEqual(outcome.stopped["final_hot_temp_f"], None)
        self.assertEqual([row["status"] for row in outcome.rows], ["stopped"])

    def test_temp_drop_non_finite_temperatures_count_as_invalid(self):
        outcome = simulate_draw(TEMP_DROP_ARGUMENTS, [make_snapshot()] + [make_snapshot(math.nan)] * 25)
        self.assertEqual(outcome.result, EXIT_SENSOR_ERROR)
        self.assertEqual(outcome.stopped["stop_reason"], "temperature_sensor_unavailable")
        # The twentieth invalid sample is still logged before stopping.
        self.assertEqual(len([row for row in outcome.rows if row["status"] == "drawing"]), 20)

    def test_valid_temperature_resets_invalid_sample_count(self):
        readings = (
            [make_snapshot()] + [RuntimeError("adc")] * 19 + [make_snapshot(120.0)]
            + [RuntimeError("adc")] * 19 + [make_snapshot(120.0)] * 2 + [RuntimeError("adc")] * 20
        )
        outcome = simulate_draw(TEMP_DROP_ARGUMENTS, readings)
        self.assertEqual(outcome.stopped["stop_reason"], "temperature_sensor_unavailable")
        self.assertEqual(len([row for row in outcome.rows if row["status"] == "drawing"]), 3)

    def test_volume_draw_sensor_error_propagates_and_closes_valve(self):
        error = RuntimeError("adc gone")
        outcome = simulate_draw(
            ["--target-gal", "1", "--enable-output"], [make_snapshot(), make_snapshot(), error]
        )
        self.assertIs(outcome.error, error)
        outcome.valve.cleanup.assert_called_once_with()
        outcome.session.close.assert_called_once_with()
        self.assertEqual(outcome.stopped["stop_reason"], "sensor_error")
        self.assertEqual(outcome.stopped["exit_code"], EXIT_SENSOR_ERROR)
        self.assertEqual(outcome.rows[-1]["status"], "stopped")
        self.assertEqual(outcome.rows[-1]["valve_state"], "closed")

    def test_keyboard_interrupt_still_closes_valve_and_writes_final_row(self):
        outcome = simulate_draw(
            ["--target-gal", "1", "--enable-output"],
            [make_snapshot(), make_snapshot(), KeyboardInterrupt()],
        )
        self.assertIsInstance(outcome.error, KeyboardInterrupt)
        outcome.valve.cleanup.assert_called_once_with()
        outcome.session.close.assert_called_once_with()
        self.assertEqual(outcome.rows[-1]["stop_reason"], "sensor_error")

    def test_valve_cleanup_error_is_raised_after_final_row(self):
        outcome = simulate_draw(
            ["--target-gal", "0.05", "--enable-output"], [make_snapshot()] * 10,
            valve_cleanup_error=OSError("gpio"), session_close_error=ValueError("socket"),
        )
        self.assertIsInstance(outcome.error, OSError)
        outcome.session.close.assert_called_once_with()
        self.assertEqual(outcome.stopped["stop_reason"], "target_reached")
        self.assertEqual(outcome.rows[-1]["status"], "completed")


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
        self.assertEqual(len(drawing), len(temperatures))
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
        self.assertEqual(len(drawing), len(temperatures))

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
            adc_counts_to_voltage(2048, NOMINAL_SENSOR_CONFIG), 2.048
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
