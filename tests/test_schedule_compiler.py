import csv
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from software.scheduling.schedule_compiler import compile_cta_schedule, parse_test_start
from software.scheduling.schedule_parser import (
    EXTENDED_SCHEDULE_COLUMNS,
    SCHEDULE_COLUMNS,
    ScheduleValidationError,
    load_schedule,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MASTER_SCHEDULE = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule.csv"


class ScheduleCompilerTests(unittest.TestCase):
    def test_unsupported_cta_ids_leave_controller_and_preview_files_untouched(self):
        with MASTER_SCHEDULE.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / "master.csv"
            machine = Path(tmp) / "schedule.csv"
            preview = Path(tmp) / "preview.csv"
            for output in (machine, preview):
                output.write_bytes(b"previous schedule\n")
            for event_id in ("load,1", 'load"1', "load\n1", "load\r1", "load\r\n1", "load1\n"):
                with self.subTest(event_id=event_id):
                    rows[0]["event_id"] = event_id
                    with master.open("w", encoding="utf-8", newline="") as handle:
                        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
                        writer.writeheader()
                        writer.writerows(rows)
                    with self.assertRaisesRegex(ScheduleValidationError, "row 2: CTA event_id cannot contain"):
                        compile_cta_schedule(
                            master, test_start=datetime(2026, 7, 22, tzinfo=timezone.utc),
                            controller_output=machine, preview_output=preview,
                        )
                    for output in (machine, preview):
                        self.assertEqual(output.read_bytes(), b"previous schedule\n")

    def test_test_start_requires_timezone(self):
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            parse_test_start("2026-07-22T12:00:00")

    def test_compiler_writes_machine_and_preview_schedules(self):
        test_start = datetime(2026, 7, 22, 19, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            machine_path = output_directory / "schedule.csv"
            preview_path = output_directory / "cta_schedule_preview.csv"
            events = compile_cta_schedule(
                MASTER_SCHEDULE,
                test_start=test_start,
                controller_output=machine_path,
                preview_output=preview_path,
            )

            self.assertEqual(
                len(events),
                sum(event.event_type == "cta" for event in load_schedule(MASTER_SCHEDULE)),
            )
            self.assertTrue(all(event.command_code != "o" for event in events))
            machine_lines = machine_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                machine_lines[0],
                "# time,command,argument,event_id,value,units,efficiency",
            )
            first_cta = next(
                event
                for event in load_schedule(MASTER_SCHEDULE)
                if event.event_type == "cta"
            )
            self.assertEqual(
                int(machine_lines[1].split(",")[0]),
                int(test_start.timestamp()) + first_cta.offset_seconds,
            )
            with preview_path.open("r", encoding="utf-8", newline="") as handle:
                preview = list(csv.DictReader(handle))
            self.assertEqual(
                preview[0]["offset_seconds"],
                str(first_cta.offset_seconds),
            )
            self.assertEqual(
                preview[0]["scheduled_pacific"],
                "2026-07-22T12:00:00-07:00",
            )

    def test_advanced_load_up_is_compiled_with_all_three_arguments(self):
        rows = [
            ["true", "advanced_1", "00:00:00", "event", "cta", "advanced_load_up", "60", "5", "100_wh", "3|6", "", "", ""],
            ["true", "test_end", "01:00:00", "event", "test", "end", "", "", "", "", "", "", ""],
        ]
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            master_path = output_directory / "master.csv"
            with master_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(SCHEDULE_COLUMNS)
                writer.writerows(rows)

            machine_path = output_directory / "schedule.csv"
            preview_path = output_directory / "preview.csv"
            compile_cta_schedule(
                master_path,
                test_start=datetime(2026, 7, 22, 19, 0, 0, tzinfo=timezone.utc),
                controller_output=machine_path,
                preview_output=preview_path,
            )
            machine_lines = machine_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(machine_lines[1], "1784746800,a,60,advanced_1,5,2,")
            with preview_path.open("r", encoding="utf-8", newline="") as handle:
                preview = list(csv.DictReader(handle))
            self.assertEqual(preview[0]["expected_operational_states"], "3|6")

    def test_advanced_load_up_max_compiles_as_65535_minutes(self):
        rows = [
            ["true", "advanced_1", "00:00:00", "event", "cta", "advanced_load_up", "max", "5", "100_wh", "3|6", "", "", ""],
            ["true", "test_end", "01:00:00", "event", "test", "end", "", "", "", "", "", "", ""],
        ]
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            master_path = output_directory / "master.csv"
            with master_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(SCHEDULE_COLUMNS)
                writer.writerows(rows)
            machine_path = output_directory / "schedule.csv"
            compile_cta_schedule(
                master_path,
                test_start=datetime(2026, 7, 22, 19, 0, 0, tzinfo=timezone.utc),
                controller_output=machine_path,
                preview_output=output_directory / "preview.csv",
            )

            machine_lines = machine_path.read_text(encoding="utf-8").splitlines()

        self.assertEqual(machine_lines[1], "1784746800,a,65535,advanced_1,5,2,")

    def test_advanced_efficiency_zero_is_compiled_as_present(self):
        rows = [
            ["true", "advanced_1", "00:00:00", "event", "cta", "advanced_load_up", "60", "5", "100_wh", "3|6", "", "", "", "0"],
            ["true", "test_end", "01:00:00", "event", "test", "end", "", "", "", "", "", "", "", ""],
        ]
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory)
            master_path = output_directory / "master.csv"
            with master_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(EXTENDED_SCHEDULE_COLUMNS)
                writer.writerows(rows)
            machine_path = output_directory / "schedule.csv"
            preview_path = output_directory / "preview.csv"
            compile_cta_schedule(
                master_path,
                test_start=datetime(2026, 7, 22, 19, 0, 0, tzinfo=timezone.utc),
                controller_output=machine_path,
                preview_output=preview_path,
            )

            machine_lines = machine_path.read_text(encoding="utf-8").splitlines()
            with preview_path.open("r", encoding="utf-8", newline="") as handle:
                preview = list(csv.DictReader(handle))

        self.assertEqual(machine_lines[1], "1784746800,a,60,advanced_1,5,2,0")
        self.assertEqual(preview[0]["advanced_efficiency"], "0")

if __name__ == "__main__":
    unittest.main()
