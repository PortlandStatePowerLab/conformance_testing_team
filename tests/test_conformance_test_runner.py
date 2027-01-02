import json
import subprocess
import argparse
import io
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from software.conformance_test_runner import (
    CtaEventReader,
    CutInStateError,
    CutInStateTracker,
    DEFAULT_MASTER_SCHEDULE,
    ProgressReporter,
    _cta_communication_warnings,
    _create_run_directory,
    _archive_station_equipment,
    _launch_water_draw,
    build_parser,
    clock_text,
    generate_final_outputs,
    publish_run_results,
    verify_results_repository,
    progress_fields,
    progress_text,
    prepare_master_schedule,
    safe_identifier,
    schedule_summary,
    stop_water_draw_at_test_end,
)
from software.scheduling.schedule_parser import load_schedule
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MASTER_SCHEDULE = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule.csv"


class ConformanceTestRunnerTests(unittest.TestCase):
    def test_cta_reader_waits_for_complete_records_across_appends(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cta_events.csv"
            reader = CtaEventReader(path)
            self.assertEqual(reader.read_new(), [])
            path.write_bytes(b"\xef\xbb\xbfevent_id,event,operational_state,nak_reason,details\r")
            self.assertEqual(reader.read_new(), [])
            with path.open("ab") as log:
                log.write(b'\ns1,operational_state,4,,\r\ns2,command_completed,,"first,\r\n')
            states = reader.read_new()
            self.assertEqual([(r.event_id, r.operational_state) for r in states], [("s1", 4)])
            self.assertEqual(reader.read_new(), [])
            with path.open("ab") as log:
                log.write(b'second \xc3')
            self.assertEqual(reader.read_new(), [])
            with path.open("ab") as log:
                log.write(b'\xa9 ""quoted""",execution=unknown\r\ns3,operational_state,0,,\n')
            rows = reader.read_new()
            self.assertEqual([r.event_id for r in rows], ["s2", "s3"])
            self.assertEqual(rows[0].nak_reason, 'first,\r\nsecond é "quoted"')
            self.assertEqual(rows[0].execution, "unknown")
            self.assertEqual(rows[1].operational_state, 0)
            self.assertEqual(reader.read_new(), [])

    def test_cta_reader_restarts_on_replacement_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cta_events.csv"
            reader = CtaEventReader(path)
            path.write_bytes(b"event,event_id\nstart,a\n")
            self.assertEqual(reader.read_new()[0].event_id, "a")
            replacement = path.with_suffix(".new")
            replacement.write_bytes(b"event_id,event\nb,start\n")
            replacement.replace(path)
            self.assertEqual(reader.read_new()[0].event_id, "b")
            path.write_bytes(b"event_id\nc\n")
            self.assertEqual(reader.read_new()[0].event_id, "c")
            path.write_bytes(b"event,event_id\nstart,d\nstop,e\n")
            self.assertEqual([r.event_id for r in reader.read_new()], ["d", "e"])
            self.assertEqual(reader.read_new(), [])

    def test_cta_reader_skips_prior_records_on_append(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cta_events.csv"
            path.write_bytes(b"event,event_id\n" + b"operational_state,old\n" * 10000)
            reader = CtaEventReader(path)
            self.assertEqual(len(reader.read_new()), 10000)
            with path.open("ab") as log:
                log.write(b"command_completed,new\n")
            with path.open("rb") as actual:
                stream = MagicMock(wraps=actual)
                with patch.object(Path, "open", return_value=stream):
                    self.assertEqual([r.event_id for r in reader.read_new()], ["new"])
                self.assertLessEqual(stream.readline.call_count, 2)
                self.assertGreater(stream.seek.call_args_list[0].args[0], 200000)

    def test_scheduled_outcome_display_preserves_event_ids_and_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cta_events.csv"
            path.write_text(
                "event_id,event,command,result,nak_reason,details\n"
                "s1,command_completed,shed,nak,Checksum error,execution=link_rejected\n"
                "s2,command_completed,shed,application_nak,Busy,execution=application_rejected\n"
                "s3,command_completed,shed,no_ack_received,,execution=unknown\n"
                "s4,command_completed,shed,timeout,,execution=unknown link_ack=received\n"
                "s5,command_completed,advanced_load_up,payload_too_large,,execution=not_sent\n"
                "s6,command_completed,shed,bad_crc,,execution=unknown\n"
                "s7,command_completed,shed,serial_disconnected,,execution=unknown\n",
                encoding="utf-8",
            )
            rows = CtaEventReader(path).read_new()
            self.assertEqual([r.event_id for r in rows], ["s1", "s2", "s3", "s4", "s5", "s6", "s7"])
            self.assertEqual([r.result for r in rows], [
                "nak", "application_nak", "no_ack_received", "timeout", "payload_too_large", "bad_crc",
                "serial_disconnected",
            ])
            self.assertEqual(rows[0].outcome_label(), "rejected at the link layer (Checksum error)")
            self.assertEqual(rows[1].outcome_label(), "rejected by the application (Busy)")
            self.assertIn("execution unknown", rows[2].outcome_label())
            self.assertIn("execution unknown", rows[3].outcome_label())
            self.assertIn("not sent", rows[4].outcome_label())
            self.assertEqual(rows[6].outcome_label(), "serial connection lost, execution unknown")
            self.assertEqual(rows[5].outcome_label(), "checksum error during response wait, execution unknown")

    def test_cta_communication_warnings_include_nak_layer_command_and_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            run_directory = Path(directory)
            (run_directory / "cta_events.csv").write_text(
                "event,command,nak_reason\n"
                "link_nak,none,Checksum error\n"
                "application_nak,basic_dr,No reason given\n"
                "operational_state,query_operational_state,\n",
                encoding="utf-8",
            )

            self.assertEqual(
                _cta_communication_warnings(run_directory),
                [
                    "Link NAK for none: Checksum error",
                    "Application NAK for basic_dr: No reason given",
                ],
            )

    def test_cut_in_tracker_accepts_transient_five_between_target_states(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        self.assertIsNone(tracker.observe(0))
        self.assertEqual(tracker.observe(4), "start_draw")
        self.assertIsNone(tracker.observe(5))
        self.assertEqual(tracker.observe(2), "stop_draw")
        self.assertIsNone(tracker.observe(5))
        self.assertEqual(tracker.observe(4), "complete")

    def test_cut_in_tracker_uses_first_expected_state_without_confirmation(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        self.assertEqual(tracker.observe(4), "start_draw")
        self.assertEqual(tracker.observe(2), "stop_draw")
        self.assertEqual(tracker.observe(4), "complete")
        self.assertIsNone(tracker.observe(5))

    def test_cut_in_tracker_resets_short_five_sequence(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        tracker.observe(4)
        tracker.observe(5)
        tracker.observe(5)
        self.assertEqual(tracker.observe(2), "stop_draw")
        self.assertEqual(tracker.consecutive_fives, 0)

    def test_cut_in_tracker_fails_on_three_consecutive_fives(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        tracker.observe(4)
        tracker.observe(5)
        tracker.observe(5)
        with self.assertRaisesRegex(CutInStateError, "three consecutive OpState 5"):
            tracker.observe(5)

    def test_cut_in_tracker_fails_on_three_read_failures(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        tracker.read_failed()
        tracker.read_failed()
        with self.assertRaisesRegex(CutInStateError, "three consecutive OpState read"):
            tracker.read_failed()

    def test_cut_in_tracker_fails_on_three_mixed_unexpected_states(self):
        tracker = CutInStateTracker(cut_in_state=2, cut_out_state=4)
        tracker.cta_completed()
        tracker.observe(4)
        tracker.observe(0)
        tracker.observe(3)
        with self.assertRaisesRegex(CutInStateError, "three consecutive unexpected"):
            tracker.observe(6)

    def test_cut_in_draw_launches_without_volume_target(self):
        event = SimpleNamespace(
            event_id="water_draw_1",
            draw_type="cut-in",
            max_draw_minutes=30.0,
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "software.conformance_test_runner.start_process"
        ) as start_process:
            _launch_water_draw(
                event,
                Path(directory),
                enable_output=True,
                sensor_configuration=None,
            )

        command = start_process.call_args.args[1]
        self.assertEqual(command[command.index("--draw-type") + 1], "cut_in")
        self.assertEqual(command[command.index("--max-run-minutes") + 1], "30.0")
        self.assertNotIn("--target-gal", command)

    def test_dependent_end_progress_reports_variable_duration(self):
        events = load_schedule(
            REPOSITORY_ROOT / "software" / "gui" / "gui_schedules" / "FHR-Normal.csv"
        )

        summary = schedule_summary(events)
        progress = progress_text(events, 60)

        self.assertTrue(summary["dependent_end"])
        self.assertEqual(summary["duration_seconds"], 53700)
        self.assertTrue(summary["duration_estimated"])
        self.assertIn("estimated remaining", progress)

    def test_archives_station_equipment_for_future_plot_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "run"
            equipment = root / "equipment"
            run.mkdir()
            equipment.mkdir()
            source = equipment / "WH-station3.json"
            public = {"equipment_id": "wh_test3", "display_name": "HPWH-3",
                      "date_added": "2026-08-20", "capacity_gallons": 50,
                      "temperature_setpoint_f": 125}
            source.write_text(json.dumps(dict(public, manufacturer="Example", model_number="M3",
                                             future_private_field="secret")),
                              encoding="utf-8")
            archived = _archive_station_equipment(
                run, hostname="WH-station3", equipment_directory=equipment
            )
            self.assertEqual(archived, run / "equipment.json")
            self.assertEqual(json.loads(archived.read_text(encoding="utf-8")), public)
            self.assertEqual(json.loads(source.read_text())["temperature_setpoint_f"], 125)
            second_run = root / "second_run"
            second_run.mkdir()
            second = _archive_station_equipment(second_run, hostname="WH-station3",
                                                equipment_directory=equipment)
            self.assertEqual(json.loads(second.read_text()), public)

    def test_archives_station_calibration_for_recording_reproducibility(self):
        from software.conformance_test_runner import _archive_station_calibration

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / "run"
            calibrations = root / "calibration"
            run.mkdir()
            calibrations.mkdir()
            source = calibrations / "WH-station4.json"
            source.write_text(
                '{"hot_water_temp":{"correction_offset_f":2.133}}',
                encoding="utf-8",
            )
            archived = _archive_station_calibration(
                run,
                hostname="WH-station4",
                calibration_directory=calibrations,
            )

            self.assertEqual(archived, run / "station_calibration.json")
            self.assertEqual(json.loads(archived.read_text()), json.loads(source.read_text()))

    def test_test_end_stops_active_water_draw_as_hard_boundary(self):
        active_draw = SimpleNamespace(event_id="water_draw_1")
        logger = Mock()

        with patch("software.conformance_test_runner.stop_process") as stop_process:
            stop_water_draw_at_test_end(
                active_draw,
                timeout_seconds=30.0,
                logger=logger,
            )

        stop_process.assert_called_once_with(
            active_draw,
            timeout_seconds=30.0,
            logger=logger,
        )
        logger.record.assert_called_once_with(
            "water_draw_test_end_cutoff",
            "stopped",
            event_id="water_draw_1",
            details={"reason": "test_end_reached"},
        )

    def test_default_master_schedule_remains_xlsx(self):
        self.assertEqual(
            build_parser().parse_args([]).master_schedule,
            DEFAULT_MASTER_SCHEDULE,
        )

    def test_explicit_test_name_is_available_for_gui_publishing(self):
        args = build_parser().parse_args(["--test-name", "FHR-Normal"])
        self.assertEqual(args.test_name, "FHR-Normal")

    def test_csv_master_schedule_is_validated_and_used_directly(self):
        with patch(
            "software.conformance_test_runner.load_schedule"
        ) as validate_schedule:
            selected = prepare_master_schedule(
                MASTER_SCHEDULE,
                Path("unused-canonical-output.csv"),
            )

        self.assertEqual(selected, MASTER_SCHEDULE)
        validate_schedule.assert_called_once_with(MASTER_SCHEDULE)

    def test_outside_communication_heartbeat_defaults_enabled(self):
        self.assertFalse(
            build_parser().parse_args([]).disable_outside_communication_heartbeat
        )
        self.assertTrue(
            build_parser()
            .parse_args(["--disable-outside-communication-heartbeat"])
            .disable_outside_communication_heartbeat
        )

    def test_result_publishing_defaults_enabled_with_opt_out(self):
        self.assertFalse(build_parser().parse_args([]).no_publish_results)
        self.assertTrue(
            build_parser().parse_args(["--no-publish-results"]).no_publish_results
        )

    def test_results_repository_preflight(self):
        from software.results_config import ACTIVE_REMOTE, DEFAULT_RESULTS_ROOT
        self.assertEqual(build_parser().parse_args([]).results_root, DEFAULT_RESULTS_ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

            git("init", "-b", "main")
            git("remote", "add", "origin", f"git@github.com:{ACTIVE_REMOTE}.git")
            verify_results_repository(root)
            nested = root / "nested"
            nested.mkdir()
            with self.assertRaisesRegex(RuntimeError, "independent"):
                verify_results_repository(nested)
            git("remote", "set-url", "--push", "origin", "https://github.com/other/archive.git")
            with self.assertRaisesRegex(RuntimeError, "fetch and push"):
                verify_results_repository(root)
            git("remote", "set-url", "--push", "origin", f"https://github.com/{ACTIVE_REMOTE}")
            verify_results_repository(root)
            git("remote", "set-url", "origin", "git@github.com:other/archive.git")
            with self.assertRaisesRegex(RuntimeError, "fetch and push"):
                verify_results_repository(root)

    @patch("software.station.station_identity.socket.gethostname", return_value="WH-station4")
    @patch("software.conformance_test_runner._run_git")
    @patch("software.conformance_test_runner.verify_results_repository")
    def test_publish_commits_only_station_run_then_rebases_and_pushes(
        self, verify, run_git, _hostname
    ):
        run_git.return_value = SimpleNamespace(
            returncode=0, stdout="/repository", stderr=""
        )
        repository = Path("/repository")
        run_directory = repository / "WH-4/test_123"

        published = publish_run_results(
            run_directory,
            "ALU-Shed-Recovery",
            repository=repository,
        )

        self.assertTrue(published)
        verify.assert_called_once_with(repository.resolve(), "origin", "main")
        pathspec = "WH-4/test_123"
        self.assertEqual(
            [call.args[1] for call in run_git.call_args_list],
            [
                ["add", "--", pathspec],
                [
                    "commit", "--only", "-m",
                    "ALU-Shed-Recovery run WH-4", "--", pathspec,
                ],
                ["pull", "--rebase", "--autostash", "origin", "main"],
                ["push", "origin", "main"],
            ],
        )

    @patch("software.station.station_identity.socket.gethostname", return_value="WH-station2")
    @patch("software.conformance_test_runner._run_git")
    @patch("software.conformance_test_runner.verify_results_repository")
    def test_publish_retries_push_after_refreshing_remote(self, _verify, run_git, _hostname):
        success = SimpleNamespace(returncode=0, stdout="/repository", stderr="")
        rejected = SimpleNamespace(returncode=1, stdout="", stderr="rejected")
        run_git.side_effect = [
            success, success, success, rejected, success, success
        ]

        published = publish_run_results(
            Path("/repository/WH-2/test_123"),
            "test",
            repository=Path("/repository"),
        )

        self.assertTrue(published)
        self.assertEqual(
            [call.args[1][0] for call in run_git.call_args_list],
            ["add", "commit", "pull", "push", "pull", "push"],
        )

    def test_schedule_summary(self):
        events = load_schedule(MASTER_SCHEDULE)
        summary = schedule_summary(events)
        self.assertEqual(summary["enabled_events"], len(events))
        self.assertEqual(
            summary["cta_events"], sum(event.event_type == "cta" for event in events)
        )
        self.assertEqual(
            summary["water_draws"],
            sum(event.event_type == "water_draw" for event in events),
        )
        self.assertEqual(summary["duration_seconds"], events[-1].offset_seconds)

    def test_run_identifier_is_sanitized(self):
        self.assertEqual(safe_identifier("test run 1"), "test_run_1")
        with self.assertRaises(argparse.ArgumentTypeError):
            safe_identifier("***")

    def test_default_run_directory_uses_schedule_name_and_timestamp(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "software.conformance_test_runner.pacific_filename_timestamp",
            return_value="2026_08_16_120000_PDT",
        ):
            run_directory = _create_run_directory(
                Path(directory),
                None,
                Path("software/gui/gui_schedules/professor_demo.csv"),
            )

        self.assertEqual(
            run_directory.name,
            "professor_demo_2026_08_16_120000_PDT",
        )

    def test_explicit_run_identifier_still_overrides_schedule_name(self):
        with tempfile.TemporaryDirectory() as directory:
            run_directory = _create_run_directory(
                Path(directory),
                "requested_name",
                Path("software/gui/gui_schedules/professor_demo.csv"),
            )

        self.assertEqual(run_directory.name, "requested_name")

    def test_progress_text_reports_time_percentage_phase_and_next_event(self):
        events = load_schedule(MASTER_SCHEDULE)
        test_end = next(
            event
            for event in events
            if event.event_type == "test" and event.action == "end"
        )
        duration = test_end.offset_seconds
        elapsed = duration / 2
        text = progress_text(events, elapsed)
        self.assertIn("50.0%", text)
        self.assertIn(f"elapsed {clock_text(elapsed)}", text)
        self.assertIn(f"remaining {clock_text(duration - elapsed)}", text)
        next_event = next(event for event in events if event.offset_seconds > elapsed)
        self.assertIn(
            f"next {next_event.event_id} in "
            f"{clock_text(next_event.offset_seconds - elapsed)}",
            text,
        )

    def test_progress_text_reports_prestart_and_completion(self):
        events = load_schedule(MASTER_SCHEDULE)
        self.assertIn("starts in 00:00:15", progress_text(events, -15))
        completed = progress_text(
            events, events[-1].offset_seconds, status="completed"
        )
        self.assertIn("100.0%", completed)
        self.assertIn("remaining 00:00:00", completed)
        self.assertIn("next none", completed)
        self.assertIn("status completed", completed)

    def test_redirected_progress_is_throttled_but_finish_is_printed(self):
        events = load_schedule(MASTER_SCHEDULE)
        output = io.StringIO()
        reporter = ProgressReporter(events, stream=output)
        reporter.update(0)
        reporter.update(1)
        reporter.finish(2, "interrupted")
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("status running", lines[0])
        self.assertIn("status interrupted", lines[1])

    def test_interactive_progress_redraws_one_terminal_line(self):
        class InteractiveStream(io.StringIO):
            def isatty(self):
                return True

        events = load_schedule(MASTER_SCHEDULE)
        output = InteractiveStream()
        reporter = ProgressReporter(events, stream=output)
        reporter.update(0)
        reporter.update(1, force=True)
        live_output = output.getvalue()
        self.assertNotIn("\n", live_output)
        self.assertEqual(live_output.count("\r\x1b[2K"), 2)
        self.assertEqual(live_output.count("\x1b[32m"), 2)
        self.assertEqual(live_output.count("\x1b[0m"), 2)

        reporter.finish(2, "completed")
        self.assertTrue(output.getvalue().endswith("\n"))

    def test_gui_progress_file_is_written_every_few_seconds(self):
        events = load_schedule(MASTER_SCHEDULE)
        clock = [100.0]
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict("os.environ", {"CONFORMANCE_GUI_STAGE_PATH": f"{directory}/runner_stage.json"}), \
                patch("software.conformance_test_runner.time.monotonic", side_effect=lambda: clock[0]):
            progress_path = Path(directory) / "runner_progress.json"
            reporter = ProgressReporter(events, stream=io.StringIO())
            reporter.update(60)
            first = json.loads(progress_path.read_text())
            clock[0] += 2
            reporter.update(62)
            self.assertEqual(json.loads(progress_path.read_text())["elapsed_seconds"], 60)
            clock[0] += 5
            reporter.update(67)
            later = json.loads(progress_path.read_text())
            self.assertFalse(Path(directory, "runner_stage.json").exists())

        self.assertEqual(first["elapsed_seconds"], 60)
        self.assertEqual(first["status"], "running")
        self.assertIn("next_event_id", first)
        self.assertIn("updated_at", first)
        self.assertEqual(later["elapsed_seconds"], 67)

    def test_progress_fields_match_progress_text(self):
        events = load_schedule(MASTER_SCHEDULE)
        fields = progress_fields(events, 60)
        self.assertIn(f"{fields['percent']:5.1f}%", progress_text(events, 60))
        self.assertIn(f"phase {fields['phase']}", progress_text(events, 60))

    def test_clock_text_supports_tests_longer_than_one_day(self):
        self.assertEqual(clock_text(25 * 3600), "25:00:00")

    def test_all_temp_drops_use_the_peak_stop_rule(self):
        commands = {}
        with tempfile.TemporaryDirectory() as directory:
            equipment = Path(directory) / "equipment.json"
            equipment.write_text(json.dumps({"temperature_setpoint_f": 125}), encoding="utf-8")
            for draw_type in ("temp drop", "fhr temp drop"):
                event = SimpleNamespace(event_id="draw", draw_type=draw_type, temp_drop_f=15.0, max_draw_minutes=60.0)
                with patch("software.conformance_test_runner.start_process") as start_process:
                    _launch_water_draw(event, Path(directory), enable_output=False,
                                       sensor_configuration=None, equipment_configuration=equipment)
                commands[draw_type] = start_process.call_args.args[1]
        for command in commands.values():
            self.assertEqual(command[command.index("--draw-type") + 1], "temp_drop")
        self.assertEqual(commands["temp drop"][commands["temp drop"].index("--stop-rule") + 1], "peak")
        self.assertEqual(commands["fhr temp drop"][commands["fhr temp drop"].index("--stop-rule") + 1], "peak")

    def test_water_draw_receives_archived_sensor_configuration(self):
        event = SimpleNamespace(event_id="water_draw_1", target_volume_gal=5.0)
        with tempfile.TemporaryDirectory() as directory:
            run_directory = Path(directory)
            configuration = run_directory / "sensor_configuration.json"
            configuration.write_text("{}", encoding="utf-8")
            with patch(
                "software.conformance_test_runner.start_process"
            ) as start_process:
                _launch_water_draw(
                    event,
                    run_directory,
                    enable_output=True,
                    sensor_configuration=configuration,
                )

        command = start_process.call_args.args[1]
        configuration_index = command.index("--sensor-configuration")
        self.assertEqual(command[configuration_index + 1], str(configuration))
        self.assertIn("--enable-output", command)

    def test_water_draw_receives_archived_station_calibration(self):
        event = SimpleNamespace(event_id="water_draw_1", target_volume_gal=5.0)
        with tempfile.TemporaryDirectory() as directory:
            run_directory = Path(directory)
            calibration = run_directory / "station_calibration.json"
            calibration.write_text("{}", encoding="utf-8")
            with patch(
                "software.conformance_test_runner.start_process"
            ) as start_process:
                _launch_water_draw(
                    event,
                    run_directory,
                    enable_output=True,
                    sensor_configuration=None,
                    station_calibration=calibration,
                )

        command = start_process.call_args.args[1]
        calibration_index = command.index("--station-calibration")
        self.assertEqual(command[calibration_index + 1], str(calibration))

    def test_energy_plot_selection_uses_positive_recorded_flow(self):
        from software.conformance_test_runner import _generate_selected_energy_take_plot
        cases = (None, "", "0\n0", "nan\ninf\n-1\nbad", "0\n0.5")
        for rows in cases:
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                if rows is not None:
                    (directory / "water_draw_1.csv").write_text("flow_gpm\n" + rows)
                with patch("software.conformance_test_runner._generate_energy_take_plot") as dry, patch(
                    "software.conformance_test_runner._generate_energy_take_water_plot"
                ) as wet:
                    _generate_selected_energy_take_plot(directory)
                self.assertEqual(wet.call_count, int(rows == "0\n0.5"))
                self.assertEqual(dry.call_count, int(rows != "0\n0.5"))

    def test_temperature_plot_is_skipped_without_temperature_data(self):
        from software.conformance_test_runner import _generate_temperature_power_water_plot

        with tempfile.TemporaryDirectory() as directory, patch(
            "software.plots.generate_temperature_power_water_plot.generate"
        ) as generate:
            self.assertIsNone(_generate_temperature_power_water_plot(Path(directory)))
            generate.assert_not_called()

    def test_temperature_plot_uses_existing_generator_with_recorded_temperature(self):
        from software.conformance_test_runner import _generate_temperature_power_water_plot

        with tempfile.TemporaryDirectory() as directory, patch(
            "software.plots.generate_temperature_power_water_plot.generate"
        ) as generate:
            run = Path(directory)
            (run / "water_draw_1.csv").write_text(
                "timestamp_pacific,hot_temp_f,flow_gpm\n2026-11-16T12:00:00-08:00,125,3\n"
            )
            _generate_temperature_power_water_plot(run)
            generate.assert_called_once_with(run, output_path=run / "temperature_power_water.png")

    def test_temperature_plot_is_skipped_when_draw_records_no_flow(self):
        from software.conformance_test_runner import _generate_temperature_power_water_plot

        with tempfile.TemporaryDirectory() as directory, patch(
            "software.plots.generate_temperature_power_water_plot.generate"
        ) as generate:
            run = Path(directory)
            (run / "water_draw_1.csv").write_text(
                "timestamp_pacific,hot_temp_f,flow_gpm\n2026-11-16T12:00:00-08:00,125,0\n"
            )
            self.assertIsNone(_generate_temperature_power_water_plot(run))
            generate.assert_not_called()

    def test_final_outputs_attempt_every_artifact_independently(self):
        output = io.StringIO()
        errors = io.StringIO()
        run_directory = Path("run")
        with (
            patch(
                "software.conformance_test_runner.generate_conformance_report",
                return_value=run_directory / "conformance_test_report.xlsx",
            ) as report,
            patch(
                "software.conformance_test_runner._generate_selected_energy_take_plot",
                return_value=run_directory / "energy_take_power_water.png",
            ) as energy_plot,
            patch(
                "software.conformance_test_runner._generate_temperature_power_water_plot",
                return_value=run_directory / "temperature_power_water.png",
            ) as temperature_plot,
            patch(
                "software.conformance_test_runner._generate_water_draw_temperature_plot",
                return_value=run_directory / "water_draw_temperature_dynamic.png",
            ) as draw_temperature_plot,
            patch(
                "software.conformance_test_runner._generate_state_verification_plot",
                side_effect=ValueError("no states"),
            ) as state_plot,
            patch(
                "software.conformance_test_runner._generate_phase_summary",
                return_value=run_directory / "phase_summary.png",
            ) as phase_summary,
            patch(
                "software.conformance_test_runner._generate_event_timeline",
                return_value=run_directory / "event_timeline.png",
            ) as event_timeline,
        ):
            generate_final_outputs(
                run_directory,
                output_stream=output,
                error_stream=errors,
            )

        report.assert_called_once_with(run_directory)
        energy_plot.assert_called_once()
        temperature_plot.assert_called_once_with(run_directory)
        draw_temperature_plot.assert_called_once_with(run_directory)
        state_plot.assert_called_once()
        phase_summary.assert_called_once()
        event_timeline.assert_called_once()
        self.assertIn("CONFORMANCE_REPORT run", output.getvalue())
        self.assertIn("ENERGY_TAKE_PLOT run", output.getvalue())
        self.assertIn("TEMPERATURE_POWER_WATER_PLOT run", output.getvalue())
        self.assertIn("PHASE_SUMMARY run", output.getvalue())
        self.assertIn("STATE_VERIFICATION_PLOT_ERROR ValueError: no states", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
