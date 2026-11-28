"""Exercise FHR Temp Drop release in the orchestrator with virtual time."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from software import conformance_test_runner as runner
from software.runtime.first_cut_out_release import CUT_OUT_DEBOUNCE_SECONDS
from software.runtime.power_csv_reader import PowerReading
from software.scheduling.schedule_parser import load_schedule

ELEMENT_WATTS = 5400.0
COMPRESSOR_WATTS = 380.0
COMPRESSOR_OFF_AT = 9000


class FhrReleaseRunnerTests(unittest.TestCase):
    def simulate(self, power_at):
        """Run FHR (fixed) -> FHR (TBD) -> TBD end with 1 s virtual ticks."""
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            source = root / "schedule.csv"
            source.write_text("test fixture")
            equipment = root / "WH-station1.json"
            equipment.write_text(json.dumps(dict(equipment_id="fixture", temperature_setpoint_f=125)))
            fixture = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-Normal.csv"
            original = load_schedule(fixture)
            first = replace(original[-2], draw_type="fhr temp drop", offset_seconds=0, source_row=3)
            second = replace(first, event_id="second", dependent_end=True, offset_seconds=50000, source_row=4)
            end = replace(original[-1], offset_seconds=100000, source_row=5)
            events = [replace(original[0], source_row=2), first, second, end]
            args = runner.build_parser().parse_args([])
            args.master_schedule = source
            args.cta_binary = source
            args.cta_schedule = root / "generated.csv"
            args.cta_controller_dir = root
            args.sensor_configuration = None
            args.no_publish_results = True
            clock = [0.0]
            launched = []

            def sleep(seconds):
                clock[0] += 1 if seconds == 0.2 else seconds
                if clock[0] > 20000:
                    raise AssertionError("Runner did not finish")

            def states():
                running = 100 <= clock[0] < COMPRESSOR_OFF_AT
                return [runner.CtaLogUpdate("operational_state", "", "", "ok", 1 if running else 0)]

            def power():
                return [PowerReading("", power_at(clock[0]))]

            def launch(event, *unused, **kwargs):
                launched.append((event.event_id, clock[0]))
                managed = Mock(event_id=event.event_id)
                managed.process.poll.return_value = 0
                managed.process.returncode = 0
                return managed

            def compile_schedule(*unused, **kwargs):
                args.cta_schedule.write_text("fixture")

            def mock(name, **kwargs):
                return stack.enter_context(patch("software.conformance_test_runner." + name, **kwargs))

            mock("sys.platform", new="linux")
            mock("time.monotonic", side_effect=lambda: clock[0])
            mock("time.sleep", side_effect=sleep)
            mock("utc_now", side_effect=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=clock[0]))
            mock("socket.gethostname", return_value="WH-station1")
            mock("DEFAULT_EQUIPMENT_DIRECTORY", new=root)
            mock("_create_run_directory", return_value=root)
            mock("_archive_station_equipment", return_value=equipment)
            mock("_archive_station_calibration", return_value=None)
            mock("compile_cta_schedule", side_effect=compile_schedule)
            mock("wait_for_power_ready")
            monitor = Mock()
            monitor.process.poll.return_value = None
            mock("start_process", return_value=monitor)
            mock("_launch_water_draw", side_effect=launch)
            mock("CtaEventReader").return_value.read_new.side_effect = states
            mock("PowerCsvReader").return_value.read_new.side_effect = power
            mock("ProgressReporter")
            mock("_write_gui_stage")
            mock("stop_process")
            mock("generate_final_outputs")
            logger = mock("RunEventLogger").return_value
            runner.run_hardware_test(args, events, canonical_schedule=source)
            return launched, logger.record.call_args_list

    @staticmethod
    def release_details(calls):
        return [call.kwargs["details"] for call in calls if call.args[:2] == ("draw_release", "released")]

    def test_next_draw_starts_at_element_cut_out(self):
        def power_at(t):
            if 100 <= t < 400:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at)
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], 400 + CUT_OUT_DEBOUNCE_SECONDS)
        self.assertLess(launched[1][1], 400 + CUT_OUT_DEBOUNCE_SECONDS + 5)
        details = self.release_details(calls)
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["trigger"], "element_cut_out")
        self.assertEqual(details[0]["temperature_condition"], "assumed_not_measured")
        self.assertTrue(any(call.args[:2] == ("fhr_release", "waiting") for call in calls))
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_next_draw_waits_for_compressor_when_element_never_runs(self):
        def power_at(t):
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at)
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], COMPRESSOR_OFF_AT)
        self.assertLess(launched[1][1], COMPRESSOR_OFF_AT + 5)
        self.assertEqual(self.release_details(calls)[0]["trigger"], "compressor_cut_out")


if __name__ == "__main__":
    unittest.main()
