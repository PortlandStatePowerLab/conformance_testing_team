"""Tests for the shared run-folder reading helpers."""

import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from software.reporting.run_files import (
    finite_float,
    pacific_wall_clock,
    parse_iso_timestamp,
    read_csv_rows,
    read_required_csv_rows,
    read_timed_values,
    water_draw_csv_paths,
)


class RunFilesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_reads_rows_and_strips_byte_order_mark(self):
        path = self.directory / "rows.csv"
        path.write_text("\ufeffa,b\n1,2\n", encoding="utf-8")
        self.assertEqual(read_csv_rows(path), [{"a": "1", "b": "2"}])

    def test_required_rows_name_the_source_kind(self):
        missing = self.directory / "missing.csv"
        with self.assertRaisesRegex(FileNotFoundError, "required plot source not found"):
            read_required_csv_rows(missing, "plot")

    def test_timestamps_accept_offsets_and_trailing_z(self):
        self.assertEqual(
            parse_iso_timestamp(" 2026-08-17T12:00:00z "),
            datetime(2026, 8, 17, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_iso_timestamp("2026-08-17T12:00:00-07:00").utcoffset(), timedelta(hours=-7)
        )
        self.assertEqual(
            pacific_wall_clock("2026-08-17T12:00:00-07:00"), datetime(2026, 8, 17, 12)
        )
        with self.assertRaises(ValueError):
            parse_iso_timestamp("not a time")

    def test_finite_float_rejects_blank_nan_and_none(self):
        self.assertEqual(finite_float(" 2.5 "), 2.5)
        self.assertEqual(finite_float(3), 3.0)
        for value in ("", None, "nan", "inf", "x"):
            self.assertIsNone(finite_float(value))

    def test_timed_values_skip_blank_and_invalid_rows_in_file_order(self):
        path = self.directory / "water_draw_1.csv"
        path.write_text(
            "timestamp_pacific,flow_gpm\n"
            "2026-08-17T12:00:02-07:00,3.0\n"
            "2026-08-17T12:00:01-07:00,nan\n"
            ",2.0\n"
            "2026-08-17T12:00:03-07:00,\n"
            "bad,1.0\n",
            encoding="utf-8",
        )
        values = read_timed_values(path, "flow_gpm")
        self.assertEqual([value for _, value in values][0], 3.0)
        self.assertTrue(math.isnan(values[1][1]))
        self.assertEqual(len(values), 2)

    def test_water_draw_paths_are_name_sorted(self):
        for name in ("water_draw_2.csv", "water_draw_1.csv", "power.csv"):
            (self.directory / name).write_text("", encoding="utf-8")
        self.assertEqual(
            [path.name for path in water_draw_csv_paths(self.directory)],
            ["water_draw_1.csv", "water_draw_2.csv"],
        )


if __name__ == "__main__":
    unittest.main()
