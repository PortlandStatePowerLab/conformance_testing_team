from datetime import datetime, timezone
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from software.runtime.fhr_cycle import HeatingSamples, release_time, first_draw_rows, update_schedule
from software.scheduling.schedule_parser import load_schedule, ScheduleValidationError
from software.scheduling.schedule_compiler import compile_cta_schedule
from software.reporting.ge_performance import assess_deferred


SOURCE = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-Shed-at-first-draw.csv"


class FhrCycleTests(unittest.TestCase):
    def test_invalid_stale_and_interrupted_samples_cannot_expire_wait(self):
        meter = HeatingSamples()
        meter.observe(1, 18)
        meter.observe(2, 0.25)
        for t in range(3, 300):
            last = meter.observe(t, 0.25)
        self.assertIsNone(release_time(last, 303, 0, 1, True))
        self.assertIsNone(release_time(meter.observe(300, None), 300, 0, 1, True))
        self.assertEqual(release_time(meter.observe(301, 0), 301, 0, 1, True), 601)
        self.assertEqual(release_time(meter.observe(311, 0), 311, 0, 1, True), 611)
        self.assertIsNone(release_time(meter.observe(312, 0.6), 312, 0, 1, True))

    def test_initial_schedule_contains_only_fixed_commands(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            events = compile_cta_schedule(SOURCE, test_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                                          controller_output=root / "schedule.csv", preview_output=root / "preview.csv")
            self.assertEqual([e.action for e in events], ["run_normal"])
            self.assertNotIn("shed", (root / "schedule.csv").read_text())
            command = next(e for e in load_schedule(SOURCE) if e.action == "shed")
            self.assertEqual(first_draw_rows(123.9, command, None, 30), [b"123,s,0,shed_1,,,"])
            log = "timestamp_pacific,event_id,event,result\n"
            log += "1970-01-01T00:02:04+00:00,shed_1,command_sent,pending\n"
            log += "1970-01-01T00:02:05+00:00,shed_1,command_completed,ok\n"
            (root / "cta_events.csv").write_text(log)
            result, warnings = assess_deferred(root, command, 123.9)
            self.assertFalse(warnings)
            self.assertEqual(result["Dispatch after valve opening (s)"], 0.1)
            (root / "cta_events.csv").write_text(log.replace(",ok", ",nak"))
            self.assertTrue(assess_deferred(root, command, 123.9)[1])

    def test_deferred_advanced_fields_and_validation(self):
        text = SOURCE.read_text()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "input.csv"
            path.write_text(text.replace(",shed,max,,,2|4", ",advanced_load_up,45,5,100_wh,3|6")
                            .replace("valve opening,,", "valve opening,0,"))
            command = next(e for e in load_schedule(path) if e.action == "advanced_load_up")
            self.assertEqual(first_draw_rows(300, command, None, 30), [b"300,a,45,shed_1,5,2,0"])
            lines = text.splitlines()
            for invalid, reason in [
                (text.replace(",TRUE,TRUE,FALSE", ",TRUE,FALSE,FALSE"), "requires FHR"),
                ("\n".join(lines[:1] + lines[2:]), "fixed start"),
                (text + lines[2].replace("shed_1", "shed_2") + "\n", "Only one TBD CTA"),
            ]:
                path.write_text(invalid)
                with self.assertRaisesRegex(ScheduleValidationError, reason):
                    load_schedule(path)

    def test_invalid_automatic_schedule(self):
        source = Path(__file__).resolve().parents[1] / "software/gui/gui_schedules/FHR-DOE-1hr.csv"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.csv"
            path.write_text(source.read_text().replace(",TRUE,FALSE", ",FALSE,TRUE"))
            with self.assertRaisesRegex(ScheduleValidationError, "requires FHR mode"):
                load_schedule(path)
            path.write_text(source.read_text().replace("Temp Drop", "FHR Temp Drop"))
            with self.assertRaisesRegex(ScheduleValidationError, "one TBD Temp Drop"):
                load_schedule(path)

    @unittest.skipUnless(os.name == "posix", "controller uses Linux directory locks")
    def test_live_schedule_lock_insert_duplicate_and_cancel(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedule.csv"
            original = b"# time,command,argument,event_id,value,units,efficiency\n123,r,0,normal,,,\n# claimed\n"
            path.write_bytes(original)
            deferred = next(e for e in load_schedule(SOURCE) if e.action == "shed")
            commands = first_draw_rows(100.1, deferred, 200.2, 30)
            fd = os.open(tmp, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with patch("software.runtime.fhr_cycle.time.monotonic", side_effect=[0, 6]):
                    with self.assertRaises(TimeoutError):
                        update_schedule(path, commands)
            finally:
                os.close(fd)
            self.assertEqual(path.read_bytes(), original)
            update_schedule(path, commands)
            self.assertEqual(path.read_bytes(), original + b"100,s,0,shed_1,,,\n201,g,30,auto_fhr_ge,,,\n")
            with self.assertRaises(ValueError):
                update_schedule(path, commands)
            update_schedule(path, commands, cancel=True)
            self.assertEqual(path.read_bytes(), original)
            claimed = original + b"# cta-dispatch-pending " + commands[0] + b"\n"
            path.write_bytes(claimed + commands[1] + b"\n")
            update_schedule(path, commands, cancel=True)
            self.assertEqual(path.read_bytes(), claimed)
