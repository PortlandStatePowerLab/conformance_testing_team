"""Exercise the orchestrator with virtual time and no connected hardware."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from software import conformance_test_runner as runner
from software.scheduling.schedule_parser import load_schedule


class RecoveryRunnerTests(unittest.TestCase):
    def simulate(self, heats, command_result=None, trace_failure=None, publish=False):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            source = root / "schedule.csv"
            source.write_text("test fixture")
            equipment = root / "WH-station1.json"
            equipment.write_text(json.dumps(dict(equipment_id="fixture", temperature_setpoint_f=125)))
            fixture = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-Normal.csv"
            original = load_schedule(fixture)
            first = replace(original[-2], offset_seconds=0, source_row=3)
            second = replace(first, event_id="second", draw_type="volume", dependent_end=True,
                             target_volume_gal=1, expected_flow_gpm=3, max_draw_minutes=None,
                             temp_drop_f=None, offset_seconds=50000, source_row=4)
            end = replace(original[-1], offset_seconds=100000, source_row=5)
            events = [replace(original[0], source_row=2), first, second, end]
            args = runner.build_parser().parse_args([])
            args.master_schedule = source
            args.cta_binary = source
            args.cta_schedule = root / "generated.csv"
            args.cta_controller_dir = root
            args.sensor_configuration = None
            args.no_publish_results = not publish
            args.results_root = root
            clock = [0.0]
            launched = []

            def sleep(seconds):
                clock[0] += 60 if seconds == 0.2 else seconds
                if clock[0] > 10000:
                    raise AssertionError("Runner did not finish")

            def updates():
                if trace_failure == "shutdown" and monitor.process.stdin.write.called:
                    return [runner.CtaLogUpdate("serial_recording_failed", "", "serial_frames", "write_failed", None)]
                state = 1 if heats and 180 <= clock[0] < 300 else 0
                readings = [runner.CtaLogUpdate("operational_state", "", "", "ok", state)]
                if trace_failure == "queue_full" and not launched:
                    readings.append(runner.CtaLogUpdate(
                        "serial_recording_failed", "", "serial_frames", trace_failure, None
                    ))
                if command_result and len(launched) == 1 and clock[0] - launched[0][1] == 60:
                    readings.append(runner.CtaLogUpdate(
                        "command_completed", original[0].event_id, "load_up", command_result, None
                    ))
                return readings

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
            mock("CtaEventReader").return_value.read_new.side_effect = updates
            mock("ProgressReporter")
            stages = mock("_write_gui_stage")
            mock("stop_process")
            mock("generate_final_outputs")
            logger = mock("RunEventLogger").return_value
            verify = mock("verify_results_repository")
            publisher = mock("publish_run_results", return_value=False)
            runner.run_hardware_test(args, events, canonical_schedule=source)
            if publish:
                verify.assert_called_once_with(root)
                self.assertEqual(publisher.call_args.kwargs["repository"], root)
            else:
                verify.assert_not_called()
                publisher.assert_not_called()
            return launched, clock[0], logger.record.call_args_list, stages.call_args_list

    def test_publish_failure_warns_gui_after_successful_test(self):
        _, _, _, stages = self.simulate(True, command_result="ok", publish=True)
        self.assertEqual(stages[-1].args[0], "completed_with_warnings")
        self.assertIn("GitHub publishing failed", stages[-1].kwargs["run_warnings"][-1])

    def test_recording_error_during_shutdown_reaches_final_stage(self):
        _, _, calls, stages = self.simulate(False, trace_failure="shutdown")
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed_with_warnings") for call in calls))
        self.assertNotIn("recording_warning", stages[0].kwargs)
        self.assertIn("trace write failed", stages[-1].kwargs["recording_warning"])

    def test_trace_warning_persists_without_changing_successful_run(self):
        baseline = self.simulate(True, command_result="ok")
        launched, finished, calls, stages = self.simulate(True, command_result="ok", trace_failure="queue_full")
        self.assertEqual((launched, finished), baseline[:2])
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed_with_warnings") for call in calls))
        first = next(i for i, stage in enumerate(stages) if "recording_warning" in stage.kwargs)
        self.assertEqual(stages[first].args[0], "running")
        self.assertEqual(stages[-1].args[0], "completed_with_warnings")
        for stage in stages[first:]:
            self.assertIn("recording queue full", stage.kwargs["recording_warning"])
        self.assertTrue(any(stage.kwargs.get("cta_status") == "Load Up acknowledged" for stage in stages))

    def test_no_heating_skips_next_volume_and_ends_after_observation(self):
        launched, finished, calls, _ = self.simulate(False)
        self.assertEqual(len(launched), 1)
        self.assertGreaterEqual(finished - launched[0][1], 1800)
        self.assertTrue(any(call.args[:2] == ("water_draw_skipped", "skipped") for call in calls))

    def test_recovery_releases_volume_without_rest_then_observes_final_draw(self):
        launched, finished, calls, _ = self.simulate(True)
        self.assertEqual([item[0] for item in launched], ["water_draw_1", "second"])
        self.assertGreaterEqual(launched[1][1], 300)
        self.assertLess(launched[1][1], 360)
        self.assertGreaterEqual(finished - launched[1][1], 600)
        self.assertLess(finished - launched[1][1], 720)
        self.assertTrue(any(call.args[:2] == ("run_finished", "completed") for call in calls))

    def test_draw_status_keeps_cta_result_during_draw_and_recovery(self):
        for result, label in (
            ("ok", "Load Up acknowledged"),
            ("nak", "Load Up rejected (NAK)"),
            ("timeout", "Load Up timed out"),
        ):
            with self.subTest(result=result):
                _, _, _, stages = self.simulate(False, command_result=result)
                messages = [
                    stage.args[1] for stage in stages
                    if stage.kwargs.get("cta_status") == label
                ]
                self.assertIn("Temp Drop water draw started", messages)
                self.assertIn("Water draw complete; observing heating recovery.", messages)

