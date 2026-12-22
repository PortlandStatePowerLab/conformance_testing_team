"""Characterize the interactive calibration tools' run() flows with fakes.

The valve, ADC / sensor session and operator input are replaced so each
tool's console output, hardware call order, cleanup and saved section can be
pinned without station hardware.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from software.calibration_tools import (
    cold_water_temp_calibration as cold,
    flow_rate_calibration as flow,
    hot_water_temp_calibration as hot,
)


def flow_snapshot(raw, gpm):
    return SimpleNamespace(flow_raw_counts=raw, flow_gpm=gpm)


class FakeAdc:
    def __init__(self):
        self.close = Mock()


class FlowRateRunTests(unittest.TestCase):
    def run_flow(self, references, *, valve=None, adc_close_error=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        args = SimpleNamespace(station="WH-station2", calibration_dir=Path(directory.name))
        valve = valve or Mock()
        adc = FakeAdc()
        if adc_close_error is not None:
            adc.close.side_effect = adc_close_error
        snapshots = (
            [flow_snapshot(100, 0.0)]
            + [flow_snapshot(100 + index % 3, 0.01) for index in range(20)]
            + [flow_snapshot(600 + index, 2.5) for index in range(15)]
        )
        reader = Mock()
        reader.get_sensor_snapshot.side_effect = snapshots
        reader_factory = Mock(return_value=reader)
        original_capture = flow.capture_flow_sample
        prompts = []
        stdout = io.StringIO()
        error = None
        with (
            patch.object(flow, "build_gpio_valve", return_value=valve),
            patch.object(flow, "build_station_adc", return_value=adc),
            patch.object(flow, "SensorReader", reader_factory),
            patch.object(flow, "console_reference_reader", side_effect=references),
            patch.object(
                flow, "capture_flow_sample",
                side_effect=lambda *a, **k: original_capture(*a, sleep=lambda _s: None, **k),
            ),
            patch.object(flow.time, "monotonic", return_value=0.0),
            patch("builtins.input", side_effect=lambda prompt: prompts.append(prompt) or ""),
            redirect_stdout(stdout),
        ):
            try:
                result = flow.run(args)
            except BaseException as raised:  # noqa: BLE001 - recorded for assertions
                result, error = None, raised
        return SimpleNamespace(
            result=result, error=error, stdout=stdout.getvalue(), prompts=prompts,
            valve=valve, adc=adc, reader_factory=reader_factory,
            path=Path(directory.name) / "WH-station2.json",
        )

    def test_successful_run_prints_summary_and_saves_flow_section(self):
        outcome = self.run_flow([2.0, 2.0, 2.0])
        self.assertEqual(outcome.result, 0)
        outcome.reader_factory.assert_called_once_with(
            outcome.adc,
            apply_hot_water_calibration=False,
            apply_cold_water_calibration=False,
            apply_flow_calibration=False,
        )
        self.assertEqual(
            outcome.valve.method_calls, [call.open(), call.close(), call.cleanup()]
        )
        outcome.adc.close.assert_called_once_with()
        self.assertEqual(outcome.prompts, ["Press Enter to open the valve and begin the flowing checks..."])
        lines = outcome.stdout.splitlines()
        self.assertEqual(lines[:4], [
            "Capturing 20 zero-flow samples with the valve closed...",
            "Zero raw average: 100.950 counts; range 100-102; hex range 0x064-0x066",
            "Zero nominal flow average: 0.0100 GPM",
            "Valve open. Complete all three checks within four minutes.",
        ])
        self.assertEqual(lines[4:7], [
            "  sensor=2.5000 GPM, raw=602.0 counts (0x25A)",
            "  sensor=2.5000 GPM, raw=607.0 counts (0x25F)",
            "  sensor=2.5000 GPM, raw=612.0 counts (0x264)",
        ])
        self.assertEqual(lines[7:11], [
            "Average meter flow: 2.000 GPM",
            "Average uncalibrated flow: 2.500 GPM",
            "Scale: 0.003952179 GPM/count",
            "Offset: -0.398972 GPM",
        ])
        self.assertEqual(lines[11:], [f"Calibration saved to {outcome.path}"])
        saved = json.loads(outcome.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["flow_rate"]["reference_readings_gpm"], [2.0, 2.0, 2.0])

    def test_non_positive_reference_aborts_and_cleans_up(self):
        outcome = self.run_flow([2.0, 0.0])
        self.assertIsInstance(outcome.error, ValueError)
        self.assertEqual(outcome.valve.method_calls, [call.open(), call.cleanup()])
        outcome.adc.close.assert_called_once_with()
        self.assertFalse(outcome.path.exists())

    def test_cleanup_failure_after_error_is_noted_not_raised(self):
        outcome = self.run_flow([flow.CalibrationTimedOut("late")], adc_close_error=OSError("adc"))
        self.assertIsInstance(outcome.error, flow.CalibrationTimedOut)
        self.assertEqual(outcome.error.__notes__, ["ADC cleanup also failed: OSError('adc')"])

    def test_cleanup_failure_without_error_is_raised(self):
        outcome = self.run_flow([2.0, 2.0, 2.0], adc_close_error=OSError("adc"))
        self.assertIsInstance(outcome.error, OSError)
        self.assertTrue(outcome.path.exists())

    def test_invalid_station_is_rejected_before_hardware(self):
        with patch.object(flow, "build_gpio_valve") as build_valve:
            with self.assertRaisesRegex(ValueError, "WH-station1 through WH-station4"):
                flow.run(SimpleNamespace(station="WH-station9", calibration_dir=Path(".")))
        build_valve.assert_not_called()


def temperature_session(field, values):
    reader = Mock()
    reader.get_sensor_snapshot.side_effect = [
        SimpleNamespace(**{f"{field}_temp_f": value, f"{field}_raw_counts": 1000 + index})
        for index, value in enumerate(values)
    ]
    return SimpleNamespace(reader=reader, close=Mock())


class TemperatureRunTests(unittest.TestCase):
    def run_tool(self, module, station, field, references, extra_patches=()):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        args = SimpleNamespace(station=station, calibration_dir=Path(directory.name))
        valve = Mock()
        session = temperature_session(field, [70.0, 120.0, 121.0, 122.0])
        stdout = io.StringIO()
        error = None
        result = None
        with (
            patch.object(module, "build_gpio_valve", return_value=valve),
            patch.object(module, "build_station_sensor_session", return_value=session) as build_session,
            patch.object(module, "console_reference_reader", side_effect=references),
            patch.object(module.time, "monotonic", return_value=0.0),
            redirect_stdout(stdout),
        ):
            for extra in extra_patches:
                extra.start()
                self.addCleanup(extra.stop)
            try:
                result = module.run(args)
            except BaseException as raised:  # noqa: BLE001 - recorded for assertions
                error = raised
        return SimpleNamespace(
            result=result, error=error, lines=stdout.getvalue().splitlines(), valve=valve,
            session=session, build_session=build_session,
            path=Path(directory.name) / f"{station}.json",
        )

    def test_hot_water_run_output(self):
        outcome = self.run_tool(hot, "WH-station3", "hot", [125.0, 126.0, 127.0])
        self.assertEqual(outcome.result, 0)
        outcome.build_session.assert_called_once_with(
            active_station_number=3, apply_hot_water_calibration=False
        )
        self.assertEqual(outcome.lines, [
            "Valve open. Complete all three checks within four minutes.",
            "Average reference: 126.00 °F",
            "Average sensor: 121.00 °F",
            "Correction offset: +5.00 °F",
            f"Calibration saved to {outcome.path}",
        ])
        self.assertEqual(outcome.valve.method_calls, [call.open(), call.close(), call.cleanup()])

    def test_cold_water_run_output_and_faucet_prompt(self):
        with patch("builtins.input", return_value="") as prompt:
            outcome = self.run_tool(cold, "WH-station1", "cold", [66.0, 66.0, 66.0])
        self.assertEqual(outcome.result, 0)
        prompt.assert_called_once_with(
            "Open the cold-only faucet and match approximately the WH-1 flow. "
            "Press Enter when both streams are running..."
        )
        outcome.build_session.assert_called_once_with(
            active_station_number=1,
            apply_hot_water_calibration=False,
            apply_cold_water_calibration=False,
        )
        self.assertEqual(outcome.lines, [
            "WH-1 valve open. Complete all three checks within four minutes.",
            "WH-1 valve closed. Close the cold faucet.",
            "Average reference: 66.00 °F",
            "Average sensor: 121.00 °F",
            "Correction offset: -55.00 °F",
            f"Calibration saved to {outcome.path}",
        ])

    def test_cold_water_error_after_faucet_reminds_operator(self):
        with patch("builtins.input", return_value=""):
            outcome = self.run_tool(cold, "WH-station1", "cold", [cold.CalibrationTimedOut("late")])
        self.assertIsInstance(outcome.error, cold.CalibrationTimedOut)
        self.assertEqual(outcome.lines[-1], "WH-1 valve secured. Close the cold faucet.")
        outcome.session.close.assert_called_once_with()
        self.assertEqual(outcome.valve.method_calls, [call.open(), call.cleanup()])

    def test_session_cleanup_error_without_active_error_is_raised(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        session = temperature_session("hot", [70.0, 120.0, 121.0, 122.0])
        session.close.side_effect = OSError("socket")
        with (
            patch.object(hot, "build_gpio_valve", return_value=Mock()),
            patch.object(hot, "build_station_sensor_session", return_value=session),
            patch.object(hot, "console_reference_reader", side_effect=[125.0] * 3),
            patch.object(hot.time, "monotonic", return_value=0.0),
            redirect_stdout(io.StringIO()),
            self.assertRaises(OSError),
        ):
            hot.run(SimpleNamespace(station="WH-station2", calibration_dir=Path(directory.name)))


class ConsoleReferenceReaderTests(unittest.TestCase):
    """Pin the prompt, parsing, EOF and timeout behavior of each console reader."""

    READERS = (
        (flow, "Check 2/3: enter McMaster-Carr SBN234 display reading in GPM: ", "flow"),
        (hot, "Check 2/3: enter Bomata T101A temperature in °F: ", "hot-water"),
        (cold, "Check 2/3: enter Bomata T101A faucet temperature in °F: ", "cold-water"),
    )

    def read_with_stdin(self, module, text, deadline):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "w") as writer:
            writer.write(text)
        stdin = os.fdopen(read_fd, "r")
        self.addCleanup(stdin.close)
        stdout = io.StringIO()
        with patch.object(sys, "stdin", stdin), patch.object(
            module.time, "monotonic", return_value=0.0
        ), redirect_stdout(stdout):
            try:
                return module.console_reference_reader(2, deadline), stdout.getvalue()
            except BaseException as error:  # noqa: BLE001 - recorded for assertions
                return error, stdout.getvalue()

    def test_prompt_and_value(self):
        for module, prompt, _ in self.READERS:
            with self.subTest(module=module.__name__):
                value, output = self.read_with_stdin(module, " 2.5 \n", 10.0)
                self.assertEqual(value, 2.5)
                self.assertEqual(output, prompt)

    def test_closed_stdin_raises_eof(self):
        for module, _, label in self.READERS:
            with self.subTest(module=module.__name__):
                error, _ = self.read_with_stdin(module, "", 10.0)
                self.assertIsInstance(error, EOFError)
                self.assertEqual(str(error), f"standard input closed during {label} calibration")

    def test_no_input_before_deadline_times_out_after_prompt(self):
        for module, prompt, label in self.READERS:
            with self.subTest(module=module.__name__):
                read_fd, write_fd = os.pipe()
                self.addCleanup(os.close, write_fd)
                stdin = os.fdopen(read_fd, "r")
                self.addCleanup(stdin.close)
                stdout = io.StringIO()
                with patch.object(sys, "stdin", stdin), patch.object(
                    module.time, "monotonic", return_value=0.0
                ), redirect_stdout(stdout), self.assertRaises(module.CalibrationTimedOut) as raised:
                    module.console_reference_reader(2, 0.01)
                self.assertEqual(str(raised.exception), f"{label} calibration exceeded 240 seconds")
                self.assertEqual(stdout.getvalue(), prompt + "\n")

    def test_expired_deadline_raises_before_prompt(self):
        for module, _, label in self.READERS:
            with self.subTest(module=module.__name__):
                error, output = self.read_with_stdin(module, "1\n", 0.0)
                self.assertIsInstance(error, module.CalibrationTimedOut)
                self.assertEqual(str(error), f"{label} calibration exceeded 240 seconds")
                self.assertEqual(output, "")


class SaveSectionTests(unittest.TestCase):
    """Pin the exact bytes and backup names each tool's save function writes."""

    SAVERS = (
        (flow.save_flow_calibration, "flow_rate"),
        (hot.save_hot_water_calibration, "hot_water_temp"),
        (cold.save_cold_water_calibration, "cold_water_temp"),
    )
    SAVED_AT = datetime(2026, 7, 4, 9, 30, 15, tzinfo=timezone(timedelta(hours=-7)))

    def test_new_file_and_update_with_backup(self):
        for save, section_name in self.SAVERS:
            with self.subTest(section=section_name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "nested" / "WH-station2.json"
                self.assertIsNone(save(path, {"a": 1.5}, saved_at=self.SAVED_AT))
                self.assertEqual(
                    path.read_text(encoding="utf-8"),
                    '{\n  "%s": {\n    "a": 1.5\n  }\n}\n' % section_name,
                )
                original = '{"power": {"vrms_scale": 0.1}, "%s": {"old": true}}' % section_name
                path.write_text(original, encoding="utf-8")
                backup = save(path, {"b": [1, 2]}, saved_at=self.SAVED_AT)
                self.assertEqual(backup, path.with_name("WH-station2_2026_07_04_093015_-0700.json.save"))
                self.assertEqual(backup.read_text(encoding="utf-8"), original)
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8")),
                    {"power": {"vrms_scale": 0.1}, section_name: {"b": [1, 2]}},
                )
                self.assertEqual(sorted(p.name for p in path.parent.iterdir()),
                                 ["WH-station2.json", backup.name])

    def test_non_object_file_is_rejected_unchanged(self):
        for save, section_name in self.SAVERS:
            with self.subTest(section=section_name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "WH-station2.json"
                path.write_text("[1]", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "must contain an object"):
                    save(path, {}, saved_at=self.SAVED_AT)
                self.assertEqual(path.read_text(encoding="utf-8"), "[1]")
                self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
