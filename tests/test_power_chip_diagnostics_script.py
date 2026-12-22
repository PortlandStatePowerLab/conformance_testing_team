"""Characterize diagnostics/power_chip_acs37800_diagnostics.py main() with fakes."""

from __future__ import annotations

import argparse
import importlib
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

MODULE = "diagnostics.power_chip_acs37800_diagnostics"


class FakeBus:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def run_main(*, samples=2, burst=3, interval=0.5, error=None):
    stub = types.ModuleType("smbus2")
    stub.SMBus = Mock(return_value=FakeBus())
    stub.i2c_msg = Mock()
    directory = tempfile.TemporaryDirectory()
    folder = Path(directory.name) / "out"
    args = argparse.Namespace(samples=samples, burst_samples=burst, interval=interval,
                              burst_delay=0.0, output_folder=folder)
    times = iter([datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 3, 4, 7, 500000)])
    fake_datetime = Mock(now=Mock(side_effect=lambda: next(times)))
    stdout, stderr = io.StringIO(), io.StringIO()
    with patch.dict(sys.modules, {"smbus2": stub}):
        sys.modules.pop(MODULE, None)
        module = importlib.import_module(MODULE)
        snapshots = iter([{"n": 1}, {"n": 2}, {"n": 3}])
        with (
            patch.object(module, "parse_args", return_value=args),
            patch.object(module, "read_configuration", side_effect=error, return_value={"cfg": 1}),
            patch.object(module, "print_configuration_summary") as summary,
            patch.object(module, "read_live_snapshot", side_effect=lambda bus: next(snapshots)),
            patch.object(module, "print_live_snapshot") as live,
            patch.object(module, "read_instantaneous_burst", return_value=[{"b": 1}]) as burst_read,
            patch.object(module.time, "sleep") as sleep,
            patch.object(module.socket, "gethostname", return_value="WH-station3"),
            patch.object(module, "datetime", fake_datetime),
            redirect_stdout(stdout), redirect_stderr(stderr),
        ):
            result = module.main()
    sys.modules.pop(MODULE, None)
    files = sorted(folder.iterdir()) if folder.exists() else []
    report = json.loads(files[0].read_text()) if files else None
    return types.SimpleNamespace(result=result, stdout=stdout.getvalue(), stderr=stderr.getvalue(),
                                 files=files, report=report, sleep=sleep, burst_read=burst_read,
                                 live=live, summary=summary, directory=directory)


class PowerChipDiagnosticScriptTests(unittest.TestCase):
    def test_report_and_transcript(self):
        outcome = run_main()
        self.addCleanup(outcome.directory.cleanup)
        self.assertEqual(outcome.result, 0)
        self.assertEqual([path.name for path in outcome.files],
                         ["acs37800_diagnostic_WH-station3_2026-01-02_030405.json"])
        self.assertEqual(outcome.report, {
            "diagnostic_program": "acs37800_power_chip_diagnostic.py",
            "read_only": True,
            "hostname": "WH-station3",
            "started_at": "2026-01-02T03:04:05",
            "i2c_bus": 1,
            "i2c_device_path": "/dev/i2c-1",
            "acs37800_i2c_address_hex": "0x60",
            "settings": {
                "live_snapshot_count": 2,
                "live_snapshot_interval_seconds": 0.5,
                "instantaneous_burst_count": 3,
                "instantaneous_burst_delay_seconds": 0.0,
            },
            "configuration": {"cfg": 1},
            "live_samples": [{"n": 1}, {"n": 2}],
            "instantaneous_burst": [{"b": 1}],
            "finished_at": "2026-01-02T03:04:07",
            "duration_seconds": 2.5,
        })
        self.assertEqual(outcome.files[0].read_text().splitlines()[1], '  "diagnostic_program": "acs37800_power_chip_diagnostic.py",')
        self.assertEqual(outcome.sleep.call_count, 1)
        self.assertEqual(outcome.stdout.splitlines(), [
            "ACS37800 power-chip diagnostic",
            "Host: WH-station3",
            "I2C: /dev/i2c-1, address 0x60",
            "Mode: READ ONLY",
            "",
            "Collecting 3 instantaneous VCODES/ICODES/PINSTANT samples...",
            "",
            f"Saved diagnostic report to: {outcome.files[0]}",
        ])

    def test_report_key_order(self):
        outcome = run_main(burst=0)
        self.addCleanup(outcome.directory.cleanup)
        self.assertEqual(list(outcome.report), [
            "diagnostic_program", "read_only", "hostname", "started_at", "i2c_bus",
            "i2c_device_path", "acs37800_i2c_address_hex", "settings", "configuration",
            "live_samples", "instantaneous_burst", "finished_at", "duration_seconds",
        ])
        self.assertEqual(outcome.report["instantaneous_burst"], [])
        outcome.burst_read.assert_not_called()

    def test_i2c_error_is_reported_and_saved(self):
        outcome = run_main(error=OSError("no ack"))
        self.addCleanup(outcome.directory.cleanup)
        self.assertEqual(outcome.result, 1)
        self.assertEqual(outcome.report["error"], {"type": "OSError", "message": "no ack"})
        self.assertNotIn("configuration", outcome.report)
        self.assertEqual(list(outcome.report)[-3:], ["error", "finished_at", "duration_seconds"])
        self.assertEqual(outcome.stderr, (
            "\nI2C ERROR: no ack\n"
            "Check I2C enablement, /dev/i2c-1, chip power, and address 0x60.\n"
        ))

    def test_invalid_arguments_exit_two_without_files(self):
        outcome = run_main(samples=0)
        self.addCleanup(outcome.directory.cleanup)
        self.assertEqual(outcome.result, 2)
        self.assertEqual(outcome.stderr, "Invalid sample count or delay.\n")
        self.assertEqual(outcome.files, [])


if __name__ == "__main__":
    unittest.main()
