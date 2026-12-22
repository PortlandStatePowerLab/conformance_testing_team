"""Characterize the power monitor's sampling loop with a scripted driver.

smbus2 is stubbed and read_measurement_values replaced by a scripted
sequence so the change-detection, heartbeat and I2C-error paths of
run_monitor can be pinned row by row and line by line.
"""

from __future__ import annotations

import csv
import io
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_power_hardware_paths import fake_smbus2


class FakeClock:
    def __init__(self, step):
        self.now = -step
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


class StopAfterWaits(threading.Event):
    def __init__(self, waits):
        super().__init__()
        self.remaining = waits

    def wait(self, timeout=None):
        self.remaining -= 1
        if self.remaining <= 0:
            self.set()
        return self.is_set()


def reading(voltage=240.0, current=0.0, power=0.0):
    return {
        "voltage_rms": voltage, "current_rms": current, "real_power": power,
        "reactive_power": 1.0, "apparent_power": 2.0, "power_factor": None,
    }


def run_scripted_monitor(readings, *, step=10.0, extra_arguments=(), calibrate_result=None):
    from software.monitoring import wh_power_monitor

    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "power.csv"
        args = wh_power_monitor.build_parser().parse_args([
            "--output-csv", str(output), "--calibration-dir", directory, *extra_arguments,
        ])
        calibrate = Mock(return_value=calibrate_result)
        load_calibration = Mock(side_effect=lambda *_: {"loaded": load_calibration.call_count})
        read = Mock(side_effect=list(readings))
        stdout = io.StringIO()
        with (
            patch.dict(sys.modules, {"smbus2": fake_smbus2([], [])}),
            patch("software.power.acs37800_driver.read_measurement_values", read),
            patch("software.power.acs37800_calibration.calibrate", calibrate),
            patch("software.power.acs37800_calibration.get_calibration_from_JSON", load_calibration),
            patch.object(wh_power_monitor.time, "monotonic", FakeClock(step)),
            patch.object(wh_power_monitor, "pacific_timestamp", return_value="TS"),
            redirect_stdout(stdout),
        ):
            result = wh_power_monitor.run_monitor(args, StopAfterWaits(len(readings)))
        text = output.read_text(encoding="utf-8")
        with output.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    return result, rows, stdout.getvalue().replace(str(output), "OUT").splitlines(), read, calibrate, text


class PowerMonitorLoopTests(unittest.TestCase):
    def test_change_detection_heartbeat_and_i2c_error_rows(self):
        readings = [
            reading(),                          # initial_sample
            reading(),                          # stable, no row
            reading(current=0.5, power=100.0),  # current, power change + heater_on
            None,                               # i2c_error
            None,                               # still failing, no row
            None, None, None, None, None,       # heartbeat once 60 s pass
            reading(current=0.5, power=100.0),  # i2c_recovered
            reading(current=0.5, power=100.0),
            reading(current=0.5, power=100.0),
            reading(current=0.5, power=100.0),
            reading(current=0.5, power=100.0),
            reading(current=0.5, power=100.0),
            reading(current=0.5, power=100.0),  # heartbeat 60 s after recovery
            reading(current=0.0, voltage=250.0),  # current, power, voltage change + heater_off
        ]
        result, rows, lines, read, _, text = run_scripted_monitor(readings)
        self.assertEqual(result, 0)
        self.assertEqual(read.call_count, len(readings))
        self.assertEqual(
            [(row["status"], row["record_reason"]) for row in rows],
            [
                ("ok", "initial_sample"),
                ("ok", "current_change|power_change|heater_on"),
                ("i2c_error", "i2c_error"),
                ("i2c_error", "heartbeat"),
                ("ok", "i2c_recovered"),
                ("ok", "heartbeat"),
                ("ok", "current_change|power_change|voltage_change|heater_off"),
            ],
        )
        self.assertEqual(text.splitlines()[0], (
            "timestamp_pacific,monitor_elapsed_seconds,status,record_reason,voltage_rms,"
            "current_rms,real_power,reactive_power,apparent_power,power_factor"
        ))
        self.assertEqual(text.splitlines()[1], "TS,10.000,ok,initial_sample,240.000,0.000,0.000,1.000,2.000,")
        self.assertEqual(text.splitlines()[3], "TS,40.000,i2c_error,i2c_error,,,,,,")
        self.assertEqual(lines[0], 'POWER_MONITOR_READY {"output_csv": "OUT", "timestamp_pacific": "TS"}')
        self.assertEqual(lines[1], 'POWER_MONITOR_RECORD {"timestamp_pacific": "TS", "status": "ok", "reasons": ["initial_sample"]}')
        self.assertEqual(lines[-1], 'POWER_MONITOR_STOPPED {"output_csv": "OUT", "timestamp_pacific": "TS"}')
        self.assertEqual(len(lines), len(rows) + 2)

    def test_duration_limit_stops_before_reading(self):
        result, rows, lines, read, _, _ = run_scripted_monitor(
            [reading()] * 5, extra_arguments=("--duration-seconds", "25")
        )
        self.assertEqual(result, 0)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(rows), 1)
        self.assertTrue(lines[-1].startswith("POWER_MONITOR_STOPPED "))

    def test_declined_calibration_exits_before_monitoring(self):
        result, rows, lines, read, calibrate, text = run_scripted_monitor(
            [reading()], extra_arguments=("--calibrate",), calibrate_result=False
        )
        self.assertEqual(result, 0)
        calibrate.assert_called_once()
        read.assert_not_called()
        self.assertEqual(rows, [])
        self.assertEqual(lines, [])
        self.assertTrue(text.startswith("timestamp_pacific,"))

    def test_saved_calibration_is_reloaded_before_monitoring(self):
        result, _, lines, read, calibrate, _ = run_scripted_monitor(
            [reading()], extra_arguments=("--calibrate",), calibrate_result=True
        )
        self.assertEqual(result, 0)
        self.assertEqual(calibrate.call_args.args[1], {"loaded": 1})
        self.assertEqual(read.call_args.args[1], {"loaded": 2})
        self.assertTrue(lines[0].startswith("POWER_MONITOR_READY "))


if __name__ == "__main__":
    unittest.main()
