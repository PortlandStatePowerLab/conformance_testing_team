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
    def simulate(self, power_at, state_at=None, cut_in_first=False, equipment_extra=None):
        """Run a schedule with 1 s virtual ticks.

        Default: FHR (fixed) -> FHR (TBD) -> TBD end. With ``cut_in_first``:
        Run Normal -> Cut-in -> FHR (TBD) -> FHR (TBD) -> TBD end (DOE preconditioning).
        """
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            source = root / "schedule.csv"
            source.write_text("test fixture")
            equipment = root / "WH-station1.json"
            equipment.write_text(json.dumps(dict(equipment_id="fixture", temperature_setpoint_f=125, **(equipment_extra or {}))))
            fixture = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-Normal.csv"
            original = load_schedule(fixture)
            first = replace(original[-2], draw_type="fhr temp drop", offset_seconds=0, source_row=3)
            second = replace(first, event_id="second", dependent_end=True, offset_seconds=50000, source_row=4)
            end = replace(original[-1], offset_seconds=100000, source_row=5)
            events = [replace(original[0], source_row=2), first, second, end]
            if cut_in_first:
                run_normal = replace(original[1], offset_seconds=0, source_row=2)
                cut_in = replace(original[-2], event_id="precondition", draw_type="cut-in", dependent_end=True,
                                 temp_drop_f=None, max_draw_minutes=30.0, offset_seconds=0, source_row=3)
                fhr_1 = replace(original[-2], event_id="fhr_1", draw_type="fhr temp drop", dependent_end=True,
                                offset_seconds=50000, source_row=4)
                fhr_2 = replace(fhr_1, event_id="fhr_2", source_row=5)
                events = [run_normal, cut_in, fhr_1, fhr_2, replace(end, source_row=6)]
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
                if state_at is not None:
                    state = state_at(clock[0])
                else:
                    state = 1 if 100 <= clock[0] < COMPRESSOR_OFF_AT else 0
                updates = [runner.CtaLogUpdate("operational_state", "", "", "ok", state)]
                if cut_in_first:
                    updates.insert(0, runner.CtaLogUpdate("command_completed", "run_normal_1", "run_normal", "ok", None))
                return updates

            def power():
                return [PowerReading("", power_at(clock[0]))]

            def launch(event, *unused, **kwargs):
                launched.append((event.event_id, clock[0]))
                managed = Mock(event_id=event.event_id)
                # A Cut-in draw keeps running until the runner stops it at cut-in.
                managed.process.poll.return_value = None if event.draw_type == "cut-in" else 0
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

    def test_first_fhr_draw_starts_five_minutes_after_cut_in_recovery_cut_out(self):
        def state_at(t):
            if t < 200 or 1000 <= t < 1400:
                return 0
            return 1 if t < 3000 else 0

        def power_at(t):
            if 1400 <= t < 1700:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if (200 <= t < 1000 or 1700 <= t < 3000) else 0.0

        launched, calls = self.simulate(power_at, state_at=state_at, cut_in_first=True)
        self.assertEqual([item[0] for item in launched], ["precondition", "fhr_1", "fhr_2"])
        self.assertGreaterEqual(launched[1][1], 1000 + runner.FHR_FIRST_DRAW_DELAY_SECONDS)
        self.assertLess(launched[1][1], 1000 + runner.FHR_FIRST_DRAW_DELAY_SECONDS + 5)
        self.assertGreaterEqual(launched[2][1], 1700 + CUT_OUT_DEBOUNCE_SECONDS)
        self.assertLess(launched[2][1], 1700 + CUT_OUT_DEBOUNCE_SECONDS + 5)
        triggers = {call.kwargs["event_id"]: call.kwargs["details"]["trigger"]
                    for call in calls if call.args[:2] == ("draw_release", "released")}
        self.assertEqual(triggers, {"fhr_1": "cut_out_plus_5_min", "fhr_2": "element_cut_out"})
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_heater_without_element_release_waits_for_compressor_cut_out(self):
        def power_at(t):
            if 100 <= t < 400:
                return ELEMENT_WATTS
            return COMPRESSOR_WATTS if 100 <= t < COMPRESSOR_OFF_AT else 0.0

        launched, calls = self.simulate(power_at, equipment_extra={"fhr_release_on_element_cut_out": False})
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], COMPRESSOR_OFF_AT)
        self.assertLess(launched[1][1], COMPRESSOR_OFF_AT + 5)
        details = self.release_details(calls)
        self.assertEqual(details[0]["trigger"], "compressor_cut_out")
        self.assertEqual(details[0]["temperature_condition"], "not_applicable")
        self.assertIs(details[0]["fhr_release_on_element_cut_out"], False)
        self.assertTrue(any(call.args[:2] == ("element_cut_out", "observed") for call in calls))


if __name__ == "__main__":
    unittest.main()
