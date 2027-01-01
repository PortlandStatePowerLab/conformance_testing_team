import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from software.runtime.fhr_cycle import HeatingSamples, release_time, schedule_ge
from software.scheduling.schedule_parser import load_schedule, ScheduleValidationError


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
            fd = os.open(tmp, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with patch("software.runtime.fhr_cycle.time.monotonic", side_effect=[0, 6]):
                    with self.assertRaises(TimeoutError):
                        schedule_ge(path, 200.2, 30)
            finally:
                os.close(fd)
            self.assertEqual(path.read_bytes(), original)
            schedule_ge(path, 200.2, 30)
            self.assertEqual(path.read_bytes(), original + b"201,g,30,auto_fhr_ge,,,\n")
            with self.assertRaises(ValueError):
                schedule_ge(path, 200.2, 30)
            schedule_ge(path, None, 30)
            self.assertEqual(path.read_bytes(), original)
