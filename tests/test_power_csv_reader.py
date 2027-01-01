"""Incremental power.csv reading for power-driven draw release."""

import tempfile
import unittest
from pathlib import Path

from software.monitoring.wh_power_monitor import CSV_COLUMNS
from software.runtime.power_csv_reader import PowerCsvReader


def power_line(timestamp, watts, status="ok"):
    values = {column: "" for column in CSV_COLUMNS}
    values.update(timestamp_pacific=timestamp, status=status, real_power=watts)
    return ",".join(values[column] for column in CSV_COLUMNS) + "\n"


HEADER = ",".join(CSV_COLUMNS) + "\n"


class PowerCsvReaderTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "power.csv"
        self.reader = PowerCsvReader(self.path)

    def tearDown(self):
        self.directory.cleanup()

    def append(self, text):
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(text)

    def test_missing_and_header_only_files_return_nothing(self):
        self.assertEqual(self.reader.read_new(), [])
        self.append(HEADER)
        self.assertEqual(self.reader.read_new(), [])

    def test_returns_only_new_rows_in_watts(self):
        self.append(HEADER + power_line("t1", "5400.000"))
        self.assertEqual([r.real_power_watts for r in self.reader.read_new()], [5400.0])
        self.assertEqual(self.reader.read_new(), [])
        self.append(power_line("t2", "380.500") + power_line("t3", "0.000"))
        readings = self.reader.read_new()
        self.assertEqual([r.timestamp_pacific for r in readings], ["t2", "t3"])
        self.assertEqual([r.real_power_watts for r in readings], [380.5, 0.0])

    def test_partial_final_line_waits_for_completion(self):
        line = power_line("t1", "5400.000")
        self.append(HEADER + line[:10])
        self.assertEqual(self.reader.read_new(), [])
        self.append(line[10:])
        self.assertEqual([r.real_power_watts for r in self.reader.read_new()], [5400.0])

    def test_invalid_rows_report_unknown_power(self):
        self.append(HEADER + power_line("t1", "", status="i2c_error") + power_line("t2", "abc"))
        self.assertEqual([r.real_power_watts for r in self.reader.read_new()], [None, None])

    def test_replaced_file_is_read_from_start(self):
        self.append(HEADER + power_line("t1", "100") + power_line("t2", "200"))
        self.reader.read_new()
        self.path.write_text(HEADER + power_line("t3", "300"), encoding="utf-8")
        self.assertEqual([r.timestamp_pacific for r in self.reader.read_new()], ["t3"])


if __name__ == "__main__":
    unittest.main()
