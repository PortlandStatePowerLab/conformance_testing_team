import tempfile
import unittest
from pathlib import Path

from software.scheduling.schedule_parser import load_schedule
from software.scheduling.xlsx_schedule_importer import (
    _column_index,
    _elapsed_time,
    _plain_number,
    import_xlsx_schedule,
    workbook_rows,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKBOOK = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule_main.xlsx"
CANONICAL = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule.csv"


class XlsxScheduleImporterTests(unittest.TestCase):
    def test_workbook_metadata_is_derived_from_action(self):
        rows = workbook_rows(WORKBOOK)
        self.assertGreater(len(rows), 0)
        for row in rows:
            if row["action"] == "end":
                self.assertEqual(row["event_type"], "test")
            elif row["action"] == "water_draw":
                self.assertEqual(row["event_type"], "water_draw")
            else:
                self.assertEqual(row["event_type"], "cta")

    def test_generated_csv_passes_schedule_validation(self):
        rows = workbook_rows(WORKBOOK)
        expected_enabled_events = sum(
            row["enabled"].strip().lower() in {"true", "1", "yes", "y"}
            for row in rows
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "canonical.csv"
            import_xlsx_schedule(WORKBOOK, destination)
            events = load_schedule(destination)
        self.assertEqual(len(events), expected_enabled_events)
        self.assertEqual(events[-1].event_id, "test_end")

    def test_checked_in_workbook_imports_to_checked_in_canonical_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "canonical.csv"
            import_xlsx_schedule(WORKBOOK, destination)
            self.assertEqual(
                destination.read_text(encoding="utf-8"),
                CANONICAL.read_text(encoding="utf-8"),
            )


class XlsxCellConversionTests(unittest.TestCase):
    def test_column_index_from_cell_reference(self):
        self.assertEqual(_column_index("A1"), 0)
        self.assertEqual(_column_index("M12"), 12)
        self.assertEqual(_column_index("AA3"), 26)

    def test_plain_number(self):
        self.assertEqual(_plain_number(" 5.0 "), "5")
        self.assertEqual(_plain_number("2.5"), "2.5")
        self.assertEqual(_plain_number("MAX"), "MAX")
        self.assertEqual(_plain_number("inf"), "inf")
        self.assertEqual(_plain_number(""), "")

    def test_elapsed_time_from_excel_days(self):
        self.assertEqual(_elapsed_time("0.5"), "12:00:00")
        self.assertEqual(_elapsed_time("1.25"), "30:00:00")
        self.assertEqual(_elapsed_time("01:02:03"), "01:02:03")
        self.assertEqual(_elapsed_time("-1"), "-1")
        self.assertEqual(_elapsed_time("TBD"), "TBD")


if __name__ == "__main__":
    unittest.main()
