"""After-the-fact temperature check for FHR Temp Drop releases."""

import csv
import tempfile
import unittest
from pathlib import Path

from software.monitoring.water_draw_monitor import CSV_COLUMNS
from software.reporting.fhr_release_check import early_outlet_peak_f, release_observation

ELEMENT_RELEASE = {"trigger": "element_cut_out", "power_before_watts": 5400.0, "power_after_watts": 380.0}


class FhrReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.draw_csv = Path(self.directory.name) / "second.csv"

    def tearDown(self):
        self.directory.cleanup()

    def write_draw(self, samples):
        with self.draw_csv.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for elapsed, temperature in samples:
                writer.writerow({"draw_elapsed_seconds": elapsed, "hot_temp_f": temperature})

    def test_peak_uses_only_first_minute(self):
        self.write_draw([(0, 80.0), (10, 118.0), (30, 123.4), (61, 129.0)])
        self.assertEqual(early_outlet_peak_f(self.draw_csv), 123.4)

    def test_missing_csv_has_no_peak(self):
        self.assertIsNone(early_outlet_peak_f(self.draw_csv))

    def test_element_release_reports_in_range(self):
        self.write_draw([(0, 90.0), (20, 124.0)])
        self.assertEqual(
            release_observation(ELEMENT_RELEASE, self.draw_csv),
            "Element cut-out (5400 W -> 380 W); early outlet peak 124.0 °F (in range 120-130 °F)",
        )

    def test_element_release_flags_out_of_range(self):
        self.write_draw([(0, 90.0), (20, 116.2)])
        self.assertIn("OUT OF RANGE", release_observation(ELEMENT_RELEASE, self.draw_csv))

    def test_compressor_release_needs_no_temperature_check(self):
        self.assertEqual(
            release_observation({"trigger": "compressor_cut_out"}, self.draw_csv),
            "Compressor cut-out (OpState idle)",
        )


if __name__ == "__main__":
    unittest.main()
