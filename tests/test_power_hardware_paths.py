"""Exercise the power monitor and calibration tool hardware paths with fakes.

Both entry points import smbus2 and the ACS37800 code lazily inside their
run functions. These tests drive those functions with a stub smbus2 module
whose bus serves fixed ACS37800 register bytes, so the deferred imports and
the calls into the power driver run on a machine without I2C.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.test_acs37800_characterization import CALIBRATION, REGISTERS, FakeBus


def fake_smbus2(opened: list[int], buses: list[FakeBus]) -> types.ModuleType:
    module = types.ModuleType("smbus2")

    class SMBus:
        def __init__(self, bus_number):
            opened.append(bus_number)

        def __enter__(self):
            return buses.pop(0) if buses else FakeBus()

        def __exit__(self, *exc_info):
            return False

    module.SMBus = SMBus
    return module


class StopAfterFirstSample(threading.Event):
    def wait(self, timeout=None):
        self.set()
        return True


class PowerHardwarePathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.calibration_directory = self.root / "calibration"
        self.calibration_directory.mkdir()
        self.opened: list[int] = []
        self.buses: list[FakeBus] = []
        for patcher in (
            patch.dict(sys.modules, {"smbus2": fake_smbus2(self.opened, self.buses)}),
            patch("socket.gethostname", return_value="WH-station2"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_power_monitor_records_fake_bus_measurement(self):
        from software.monitoring import wh_power_monitor

        (self.calibration_directory / "WH-station2.json").write_text(
            json.dumps({"power": CALIBRATION}), encoding="utf-8"
        )
        output = self.root / "power.csv"
        args = wh_power_monitor.build_parser().parse_args([
            "--output-csv", str(output),
            "--calibration-dir", str(self.calibration_directory),
            "--sample-interval-seconds", "0.01",
        ])
        with redirect_stdout(io.StringIO()) as stdout:
            result = wh_power_monitor.run_monitor(args, StopAfterFirstSample())

        self.assertEqual(result, 0)
        self.assertEqual(self.opened, [1])
        self.assertIn("POWER_MONITOR_READY", stdout.getvalue())
        with output.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        power_full_scale = (0.012 * 2**16) * (0.004 * 2**16)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["voltage_rms"], f"{19900 * 0.012:.3f}")
        self.assertEqual(rows[0]["current_rms"], f"{4950 * 0.004:.3f}")
        self.assertEqual(
            rows[0]["real_power"], f"{12000 / 2**15 * power_full_scale:.3f}"
        )

    def test_power_calibration_tool_calibrates_with_fake_bus(self):
        from software.calibration_tools import power_calibration

        zero_volts = dict(REGISTERS)
        zero_volts[0x20] = (5000 << 16) | 100
        zero_amps = dict(REGISTERS)
        zero_amps[0x20] = (50 << 16) | 100
        self.buses.append(FakeBus(zero_volts, zero_amps, REGISTERS, REGISTERS))
        answers = ["", "", "240", "", "19.8", "", "0", "1"]
        with patch("builtins.input", side_effect=answers), patch.object(
            power_calibration, "monitor_power"
        ) as monitor, redirect_stdout(io.StringIO()):
            result = power_calibration.run(self.calibration_directory)

        self.assertEqual(result, 0)
        self.assertEqual(self.opened, [1])
        stored = json.loads(
            (self.calibration_directory / "WH-station2.json").read_text()
        )
        self.assertAlmostEqual(stored["power"]["vrms_scale"], 240 / 19900)
        monitor.assert_called_once()
        _, calibration, duration = monitor.call_args.args
        self.assertEqual(duration, 60)
        self.assertAlmostEqual(calibration["irms_scale"], 19.8 / 4950)
        measurement = monitor.call_args.kwargs["read_measurement"](
            FakeBus(), calibration
        )
        self.assertAlmostEqual(measurement["voltage_rms"], 240.0)


if __name__ == "__main__":
    unittest.main()
