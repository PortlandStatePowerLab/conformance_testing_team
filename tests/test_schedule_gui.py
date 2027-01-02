import argparse
import csv
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from unittest.mock import patch

from software.station.hardware_preflight import PreflightCheck
from software.gui.schedule_gui import (
    DEFAULT_IDLE_TIMEOUT_HOURS,
    current_run,
    dismiss_current_run,
    delete_current_stopped_results,
    derive_rows,
    editor_metadata,
    friendly_schedule_name,
    load_station_equipment,
    load_schedule_rows,
    launch_run,
    normalize_schedule_name,
    positive_hours,
    run_is_active,
    request_current_run_stop,
    save_schedule,
    schedule_uses_water,
    ScheduleGuiHandler,
    serve_until_idle,
    shared_schedule_choices,
    shared_schedule_filename,
    station_suffix_from_hostname,
    validate_rows,
)
from software.scheduling.schedule_parser import ScheduleValidationError, load_schedule


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MASTER_SCHEDULE = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule.csv"


def master_rows():
    with MASTER_SCHEDULE.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class ScheduleGuiTests(unittest.TestCase):
    def test_active_run_stop_request_is_persisted_for_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = Path(directory)
            run = runs / "run_one"
            run.mkdir()
            (runs / "current.json").write_text('{"run_id":"run_one"}', encoding="utf-8")
            (run / "status.json").write_text(
                '{"run_id":"run_one","state":"running"}', encoding="utf-8"
            )

            status = request_current_run_stop(runs)

            self.assertEqual(status["state"], "stopping")
            self.assertTrue((run / "stop_requested.json").is_file())
            saved = json.loads((run / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "stopping")

    def test_stopped_result_directory_can_be_deleted_after_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "gui_runs"
            result_root = root / "results"
            run = runs / "run_one"
            result = result_root / "WH-3" / "stopped_run"
            run.mkdir(parents=True)
            result.mkdir(parents=True)
            (result / "measurements.csv").write_text("data", encoding="utf-8")
            (runs / "current.json").write_text('{"run_id":"run_one"}', encoding="utf-8")
            (run / "status.json").write_text(
                json.dumps(
                    {
                        "run_id": "run_one",
                        "state": "stopped",
                        "result_directory": str(result),
                    }
                ),
                encoding="utf-8",
            )

            status = delete_current_stopped_results(
                runs, results_root=result_root
            )

            self.assertFalse(result.exists())
            self.assertTrue(status["results_deleted"])
            self.assertTrue(run.is_dir())

    def test_hardware_is_busy_only_for_active_run_states(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = Path(directory)
            run = runs / "run_one"
            run.mkdir()
            (runs / "current.json").write_text('{"run_id":"run_one"}', encoding="utf-8")
            status = run / "status.json"
            for state in ("launching", "running", "finalizing", "generating_outputs"):
                status.write_text(json.dumps({"state": state}), encoding="utf-8")
                self.assertTrue(run_is_active(runs), state)
            status.write_text('{"state":"completed"}', encoding="utf-8")
            self.assertFalse(run_is_active(runs))

    def test_dependent_end_schedule_reports_variable_duration(self):
        path = REPOSITORY_ROOT / "software" / "gui" / "gui_schedules" / "FHR-Normal.csv"
        rows = load_schedule_rows(path)
        _, summary = validate_rows(rows)

        self.assertTrue(summary["dependent_end"])
        self.assertEqual(summary["duration_seconds"], 53700)
        self.assertTrue(summary["duration_estimated"])

    def test_station_equipment_is_selected_and_validated_by_hostname(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "equipment" / "WH-station1.json"
            path.parent.mkdir(parents=True)
            equipment = {
                "equipment_id": "wh_test1",
                "display_name": "HPWH-1",
                "manufacturer": "Example Make",
                "model_number": "Example Model 1",
                "year": 2000,
                "voltage": "240 VAC",
                "capacity_gallons": 50,
                "station_id": "WH-station1",
                "date_added": "2026-08-20",
                "temperature_setpoint_f": 125.0,
                "setpoint_conversion": {"supported": False},
            }
            path.write_text(json.dumps(equipment), encoding="utf-8")
            self.assertEqual(
                load_station_equipment("WH-station1", path.parent), equipment
            )
            public = Path(directory) / "equipment" / path.name
            self.assertEqual(json.loads(public.read_text())["setpoint_conversion"], {"supported": False})
            equipment["setpoint_conversion"] = {"supported": "false"}
            path.write_text(json.dumps(equipment), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "setpoint_conversion.supported"):
                load_station_equipment("WH-station1", path.parent)
            self.assertEqual(json.loads(public.read_text())["setpoint_conversion"], {"supported": False})
            equipment["setpoint_conversion"] = {"supported": False}
            equipment["fhr_release_on_element_cut_out"] = False
            path.write_text(json.dumps(equipment), encoding="utf-8")
            self.assertEqual(
                load_station_equipment("WH-station1", path.parent), equipment
            )
            equipment["fhr_release_on_element_cut_out"] = "no"
            path.write_text(json.dumps(equipment), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must be true or false"):
                load_station_equipment("WH-station1", path.parent)
            del equipment["fhr_release_on_element_cut_out"]
            equipment["station_id"] = "WH-station2"
            path.write_text(json.dumps(equipment), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match"):
                load_station_equipment("WH-station1", path.parent)

    def test_default_idle_timeout_is_168_hours(self):
        self.assertEqual(DEFAULT_IDLE_TIMEOUT_HOURS, 168.0)

    def test_idle_timeout_accepts_decimal_hours(self):
        self.assertEqual(positive_hours("0.2"), 0.2)
        for invalid in ("0", "-1", "inf", "not-a-number"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(argparse.ArgumentTypeError):
                    positive_hours(invalid)

    def test_idle_server_loop_exits_and_honors_activity_reset(self):
        class Clock:
            value = 0.0

            def __call__(self):
                return self.value

        class Server:
            def __init__(self, clock):
                self.clock = clock
                self.calls = 0
                self.timeout = None

            def handle_request(self):
                self.calls += 1
                self.clock.value += 4.0
                if self.calls == 1:
                    self.last_http_activity = self.clock()

        clock = Clock()
        server = Server(clock)

        self.assertTrue(
            serve_until_idle(server, 10.0, monotonic=clock)
        )
        self.assertEqual(server.calls, 4)
        self.assertLessEqual(server.timeout, 1.0)

    def test_metadata_comes_from_existing_python_definitions(self):
        metadata = editor_metadata("WH-station3")
        actions = {item["action"]: item for item in metadata["actions"]}

        self.assertEqual(actions["load_up"]["event_type"], "cta")
        self.assertEqual(actions["load_up"]["expected_operational_states"], [3, 6])
        self.assertEqual(
            actions["water_draw"]["fields"],
            ["draw_type", "target_volume_gal", "expected_flow_gpm", "temp_drop_f", "max_draw_minutes"],
        )
        self.assertIn("100_wh", metadata["advanced_units"])
        self.assertTrue(metadata["hostname"])
        self.assertEqual(metadata["station_suffix"], "WH_3")
        self.assertEqual(
            [item["value"] for item in metadata["advanced_efficiencies"]],
            list(range(11)),
        )

    def test_technical_fields_are_derived_from_action(self):
        source = master_rows()
        for row in source:
            row["event_id"] = "browser value is ignored"
            row["event_type"] = "browser value is ignored"
            row["expected_operational_states"] = "255"

        derived = derive_rows(source)

        self.assertEqual(derived[0]["event_id"], "load_up_1")
        self.assertEqual(derived[0]["event_type"], "cta")
        self.assertEqual(derived[0]["expected_operational_states"], "3|6")
        self.assertEqual(derived[-1]["event_id"], "test_end")
        self.assertEqual(derived[-1]["event_type"], "test")

    def test_existing_canonical_rows_validate_without_gui_rules(self):
        rows, summary = validate_rows(master_rows())

        self.assertEqual(len(rows), summary["enabled_events"])
        self.assertGreater(summary["cta_events"], 0)
        self.assertGreater(summary["water_draws"], 0)

    def test_fhr_temp_drop_rows_save_and_reload(self):
        path = REPOSITORY_ROOT / "software" / "gui" / "gui_schedules" / "FHR-Normal.csv"
        rows = load_schedule_rows(path)
        first_draw = next(row for row in rows if row["event_type"] == "water_draw")
        first_draw["draw_type"] = "FHR Temp Drop"
        end_index = next(index for index, row in enumerate(rows) if row["action"] == "end")
        for number in (2, 3):
            rows.insert(end_index, {**first_draw, "event_id": f"water_draw_{number}", "time_after_start": "TBD"})
            end_index += 1

        with tempfile.TemporaryDirectory() as directory:
            destination, summary = save_schedule(Path(directory), "fhr_gui_test", rows)
            draws = [event for event in load_schedule(destination) if event.event_type == "water_draw"]
            saved_types = [row["draw_type"] for row in load_schedule_rows(destination) if row["draw_type"]]

        self.assertEqual(saved_types, ["FHR Temp Drop"] * 3)
        self.assertEqual([draw.draw_type for draw in draws], ["fhr temp drop"] * 3)
        self.assertEqual([draw.dependent_end for draw in draws], [False, True, True])
        self.assertTrue(summary["dependent_end"])

    def test_fhr_start_conflict_can_be_reopened_and_corrected(self):
        source = REPOSITORY_ROOT / "software/gui/gui_schedules/FHR-Shed-at-first-draw.csv"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fhr_cpe.csv"
            path.write_text(source.read_text().replace("shed", "critical_peak")
                            .replace("critical_peak_1,TBD", "critical_peak_1,00:00:00"))
            with self.assertRaisesRegex(ScheduleValidationError, "Run Normal, Critical Peak.*TBD"):
                load_schedule(path)
            rows = load_schedule_rows(path)
            with self.assertRaisesRegex(ScheduleValidationError, "FHR schedule conflict"):
                save_schedule(path.parent, path.stem, rows)
            rows[1]["time_after_start"] = "TBD"
            save_schedule(path.parent, path.stem, rows)
            self.assertTrue(next(e for e in load_schedule(path) if e.action == "critical_peak").dependent_end)

    def test_first_draw_command_survives_editor_round_trip(self):
        path = REPOSITORY_ROOT / "software/gui/gui_schedules/FHR-Shed-at-first-draw.csv"
        with tempfile.TemporaryDirectory() as directory:
            destination, summary = save_schedule(Path(directory), "fhr_shed", load_schedule_rows(path))
            commands = [e for e in load_schedule(destination) if e.event_type == "cta"]
            self.assertEqual(summary["cta_events"], 2)
            self.assertEqual({e.action: e.dependent_end for e in commands}, {"run_normal": False, "shed": True})

    def test_fhr_doe_one_hour_schedule_saves_and_reloads(self):
        path = REPOSITORY_ROOT / "software" / "gui" / "gui_schedules" / "FHR-DOE-1hr.csv"
        rows = load_schedule_rows(path)
        with tempfile.TemporaryDirectory() as directory:
            destination, summary = save_schedule(Path(directory), "fhr_final_gui_test", rows)
            draws = [event for event in load_schedule(destination) if event.event_type == "water_draw"]
            saved_types = [row["draw_type"] for row in load_schedule_rows(destination) if row["draw_type"]]
        self.assertEqual(saved_types, ["Cut-in", "Temp Drop"])
        self.assertTrue(all(draw.fhr_enabled and not draw.fhr_grid_emergency for draw in draws))
        self.assertTrue(summary["dependent_end"])

    def test_save_is_canonical_and_loadable_by_existing_parser(self):
        with tempfile.TemporaryDirectory() as directory:
            destination, summary = save_schedule(
                Path(directory), "gui_test", master_rows()
            )

            events = load_schedule(destination)
            loaded_rows = load_schedule_rows(destination)

        self.assertEqual(destination.name, "gui_test.csv")
        self.assertEqual(len(events), summary["enabled_events"])
        self.assertEqual(
            [
                {key: row[key] for key in master_rows()[0]}
                for row in loaded_rows
            ],
            master_rows(),
        )
        self.assertTrue(
            all(row["advanced_efficiency"] == "" for row in loaded_rows)
        )

    def test_invalid_update_does_not_overwrite_valid_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule_directory = Path(directory)
            destination, _ = save_schedule(
                schedule_directory, "protected", master_rows()
            )
            original = destination.read_bytes()
            invalid_rows = master_rows()
            invalid_rows[-1]["enabled"] = "FALSE"

            with self.assertRaises(ScheduleValidationError):
                save_schedule(schedule_directory, "protected", invalid_rows)

            self.assertEqual(destination.read_bytes(), original)

    def test_identical_save_preserves_existing_file_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule_directory = Path(directory)
            destination, _ = save_schedule(
                schedule_directory, "unchanged", master_rows()
            )
            existing = b"\xef\xbb\xbf" + destination.read_bytes().replace(b"\n", b"\r\n")
            destination.write_bytes(existing)

            saved, _ = save_schedule(
                schedule_directory, "unchanged", load_schedule_rows(destination)
            )

            self.assertEqual(saved, destination)
            self.assertEqual(destination.read_bytes(), existing)

    def test_schedule_name_cannot_escape_schedule_directory(self):
        for invalid in ("../outside", "nested/name", "", ".hidden", "name.csv.exe"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    normalize_schedule_name(invalid)

        self.assertEqual(normalize_schedule_name("test-one.csv"), "test-one.csv")

    def test_schedule_names_are_shared_and_reversible(self):
        self.assertEqual(station_suffix_from_hostname("WH-station1"), "WH_1")
        self.assertEqual(
            shared_schedule_filename("alu_efficiency_test"),
            "alu_efficiency_test.csv",
        )
        self.assertEqual(
            shared_schedule_filename("alu_efficiency_test.csv"),
            "alu_efficiency_test.csv",
        )
        self.assertEqual(
            friendly_schedule_name("alu_efficiency_test.csv"),
            "alu_efficiency_test",
        )

    def test_schedule_list_contains_all_shared_schedules(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule_directory = Path(directory)
            for filename in (
                "alpha.csv",
                "beta.csv",
            ):
                (schedule_directory / filename).touch()

            choices = shared_schedule_choices(schedule_directory)

        self.assertEqual(
            choices,
            [
                {"filename": "alpha.csv", "name": "alpha"},
                {"filename": "beta.csv", "name": "beta"},
            ],
        )

    def test_preflight_mode_is_derived_from_saved_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule_directory = Path(directory)
            water_path, _ = save_schedule(
                schedule_directory, "water", master_rows()
            )
            no_water_rows = [
                row for row in master_rows() if row["event_type"] != "water_draw"
            ]
            dry_path, _ = save_schedule(
                schedule_directory, "dry", no_water_rows
            )

            self.assertTrue(schedule_uses_water(water_path))
            self.assertFalse(schedule_uses_water(dry_path))

    def test_launch_run_snapshots_schedule_and_rejects_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schedules = root / "schedules"
            runs = root / "runs"
            schedule, _ = save_schedule(schedules, "safe", master_rows())
            fake_process = unittest.mock.Mock()
            with patch("software.gui.schedule_gui.subprocess.Popen", return_value=fake_process) as popen:
                launched = launch_run(runs, schedule, water=True)
                snapshot = Path(launched["schedule_snapshot"])
                self.assertEqual(snapshot.read_bytes(), schedule.read_bytes())
                self.assertEqual(current_run(runs)["state"], "launching")
                self.assertEqual(launched["result_name"], "safe")
                command = popen.call_args.args[0]
                self.assertEqual(command[command.index("--result-name") + 1], "safe")
                with self.assertRaisesRegex(RuntimeError, "already active"):
                    launch_run(runs, schedule, water=True)

    def test_only_terminal_run_can_be_dismissed(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = Path(directory)
            run = runs / "run_one"
            run.mkdir()
            (runs / "current.json").write_text('{"run_id":"run_one"}', encoding="utf-8")
            (run / "status.json").write_text(
                '{"run_id":"run_one","state":"running"}', encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "active test"):
                dismiss_current_run(runs)
            (run / "status.json").write_text(
                '{"run_id":"run_one","state":"completed"}', encoding="utf-8"
            )
            dismiss_current_run(runs)
            self.assertIsNone(current_run(runs))
            self.assertTrue((run / "status.json").is_file())

    def test_preflight_endpoint_streams_checks_and_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule_directory = Path(directory)
            schedule_path, _ = save_schedule(
                schedule_directory, "stream_test", master_rows()
            )
            handler = type(
                "TestScheduleGuiHandler",
                (ScheduleGuiHandler,),
                {
                    "schedule_directory": schedule_directory,
                    "hostname": "WH-station1",
                    "station_suffix": "WH_1",
                    "log_message": lambda *args: None,
                },
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def fake_preflight(args, on_check=None):
                checks = [
                    PreflightCheck("platform", True, "linux"),
                    PreflightCheck("ACS37800", False, "not found"),
                ]
                for check in checks:
                    on_check(check)
                return checks

            try:
                request = Request(
                    f"http://127.0.0.1:{server.server_port}/api/preflight",
                    data=json.dumps({"filename": schedule_path.name}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with patch(
                    "software.gui.schedule_gui.run_preflight",
                    side_effect=fake_preflight,
                ):
                    with urlopen(request, timeout=5) as response:
                        events = [json.loads(line) for line in response]
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

        self.assertEqual(events[0]["type"], "start")
        self.assertTrue(events[0]["water"])
        self.assertEqual([event["type"] for event in events[1:3]], ["check", "check"])
        self.assertEqual(events[-1]["type"], "summary")
        self.assertEqual(events[-1]["failed"], 1)

    def test_wh_information_endpoint_returns_decoded_result(self):
        handler = type(
            "TestScheduleGuiHandler",
            (ScheduleGuiHandler,),
            {
                "hostname": "WH-station1",
                "station_suffix": "WH_1",
                "log_message": lambda *args: None,
            },
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        expected = {
            "timestamp_pacific": "2026-08-17T12:34:56.000-07:00",
            "cta2045_version": "B",
            "bitmap": "0x00000141",
            "raw_bitmap": "0x00000141",
            "customer_override": False,
            "capabilities": [
                {"bit": 0, "name": "Cycling"},
                {"bit": 6, "name": "Advanced Load Up"},
                {"bit": 8, "name": "SGD Efficiency Level"},
            ],
        }
        try:
            request = Request(
                f"http://127.0.0.1:{server.server_port}/api/wh-information",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with patch("software.gui.schedule_gui.read_wh_information", return_value=expected):
                with urlopen(request, timeout=5) as response:
                    result = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(result, expected)

    def test_unknown_browser_fields_are_rejected(self):
        rows = master_rows()
        rows[0]["unexpected"] = "value"

        with self.assertRaisesRegex(ValueError, "unknown fields"):
            validate_rows(rows)

    def test_efficiency_zero_survives_gui_save_and_reload(self):
        rows = [
            {
                "enabled": "TRUE",
                "event_id": "ignored",
                "time_after_start": "00:00:00",
                "phase": "event",
                "event_type": "cta",
                "action": "advanced_load_up",
                "event_duration_minutes": "60",
                "advanced_value": "5",
                "advanced_units": "100_wh",
                "expected_operational_states": "",
                "target_volume_gal": "",
                "expected_flow_gpm": "",
                "notes": "",
                "advanced_efficiency": "0",
            },
            {
                "enabled": "TRUE",
                "event_id": "ignored",
                "time_after_start": "01:00:00",
                "phase": "",
                "event_type": "test",
                "action": "end",
                "event_duration_minutes": "",
                "advanced_value": "",
                "advanced_units": "",
                "expected_operational_states": "",
                "target_volume_gal": "",
                "expected_flow_gpm": "",
                "notes": "",
                "advanced_efficiency": "",
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            destination, _ = save_schedule(Path(directory), "efficiency_zero", rows)
            loaded = load_schedule_rows(destination)
            event = load_schedule(destination)[0]

        self.assertEqual(loaded[0]["advanced_efficiency"], "0")
        self.assertEqual(event.advanced_efficiency, 0)


if __name__ == "__main__":
    unittest.main()
