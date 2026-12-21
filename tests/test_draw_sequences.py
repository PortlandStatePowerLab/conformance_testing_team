"""Schedule validation for recovery-dependent draw sequences."""

import csv
import tempfile
import unittest
from pathlib import Path

from software.scheduling.schedule_parser import (
    DRAW_EXTENDED_SCHEDULE_COLUMNS, ScheduleValidationError, load_schedule,
)


class DrawSequenceTests(unittest.TestCase):
    def load(self, draws, end="TBD"):
        rows = [dict(enabled="TRUE", event_id="normal", time_after_start="00:00:00",
                     event_type="cta", action="run_normal", event_duration_minutes="max")]
        for index, (kind, start, *extra) in enumerate(draws):
            row = dict(enabled="TRUE", event_id=f"draw_{index}", time_after_start=start,
                       event_type="water_draw", action="water_draw", draw_type=kind)
            if kind == "Volume":
                row.update(target_volume_gal="5", expected_flow_gpm="3")
            else:
                row["max_draw_minutes"] = "60"
                if kind in ("Temp Drop", "FHR Temp Drop"):
                    row["temp_drop_f"] = "15"
            for fields in extra:
                row.update(fields)
            rows.append(row)
        rows.append(dict(enabled="TRUE", event_id="end", time_after_start=end,
                         event_type="test", action="end"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.csv"
            with path.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=DRAW_EXTENDED_SCHEDULE_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
            return load_schedule(path)

    def test_supported_recovery_sequences(self):
        for kinds in (
            ("Temp Drop", "Temp Drop", "Temp Drop"),
            ("Temp Drop", "Volume"),
            ("Cut-in", "Volume"),
            ("Cut-in", "Temp Drop", "Volume"),
            ("Volume", "Temp Drop", "Volume"),
        ):
            with self.subTest(kinds=kinds):
                starts = ["TBD" if kinds[0] == "Cut-in" else "00:10:00"] + ["TBD"] * (len(kinds) - 1)
                events = self.load(zip(kinds, starts))
                draws = [event for event in events if event.event_type == "water_draw"]
                self.assertEqual([event.draw_type for event in draws], [kind.lower() for kind in kinds])
                self.assertTrue(all(event.dependent_end for event in draws[1:]))
                self.assertTrue(events[-1].dependent_end)

    def test_cut_in_cannot_follow_another_draw(self):
        with self.assertRaisesRegex(ScheduleValidationError, "only as the first"):
            self.load([("Temp Drop", "00:10:00"), ("Cut-in", "TBD"), ("Volume", "TBD")])

    def test_subsequent_draws_cannot_use_fixed_times_after_temp_drop(self):
        for kind in ("Temp Drop", "Volume"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ScheduleValidationError, "must use TBD"):
                self.load([("Temp Drop", "00:10:00"), (kind, "01:30:00")])

    def test_first_draw_cannot_be_tbd_unless_cut_in(self):
        for kind in ("Temp Drop", "Volume"):
            with self.subTest(kind=kind), self.assertRaises(ScheduleValidationError):
                self.load([(kind, "TBD")])

    def test_fhr_temp_drop_sequences(self):
        for kinds in (
            ("FHR Temp Drop", "FHR Temp Drop", "FHR Temp Drop"),
            ("Volume", "FHR Temp Drop"),
            ("Temp Drop", "FHR Temp Drop"),
            ("FHR Temp Drop", "Temp Drop"),
            ("FHR Temp Drop", "Volume"),
        ):
            with self.subTest(kinds=kinds):
                starts = ["00:10:00"] + ["TBD"] * (len(kinds) - 1)
                events = self.load(zip(kinds, starts))
                draws = [event for event in events if event.event_type == "water_draw"]
                self.assertEqual([event.draw_type for event in draws], [kind.lower() for kind in kinds])
                self.assertTrue(all(event.dependent_end for event in draws[1:]))
                self.assertTrue(events[-1].dependent_end)

    def test_fhr_temp_drop_uses_temp_drop_fields(self):
        events = self.load([("FHR Temp Drop", "00:10:00")])
        draw = next(event for event in events if event.event_type == "water_draw")
        self.assertEqual(draw.temp_drop_f, 15.0)
        self.assertEqual(draw.max_draw_minutes, 60.0)
        self.assertEqual(draw.expected_draw_seconds, 3600.0)

    def test_first_fhr_temp_drop_requires_fixed_start(self):
        with self.assertRaisesRegex(ScheduleValidationError, "first FHR Temp Drop draw requires a fixed start"):
            self.load([("FHR Temp Drop", "TBD")])

    def test_later_fhr_temp_drop_requires_tbd(self):
        for previous in ("Volume", "Temp Drop", "FHR Temp Drop"):
            with self.subTest(previous=previous), self.assertRaisesRegex(ScheduleValidationError, "must use TBD"):
                self.load([(previous, "00:10:00"), ("FHR Temp Drop", "01:30:00")])

    def test_fhr_temp_drop_may_follow_cut_in_preconditioning(self):
        events = self.load([("Cut-in", "TBD"), ("FHR Temp Drop", "TBD"), ("FHR Temp Drop", "TBD")])
        draws = [event for event in events if event.event_type == "water_draw"]
        self.assertEqual([event.draw_type for event in draws], ["cut-in", "fhr temp drop", "fhr temp drop"])
        self.assertTrue(all(event.dependent_end for event in draws))

    def test_fhr_final_ends_the_doe_sequence(self):
        events = self.load([("Cut-in", "TBD"), ("FHR Temp Drop", "TBD"), ("FHR Final", "TBD")])
        draws = [event for event in events if event.event_type == "water_draw"]
        self.assertEqual([event.draw_type for event in draws], ["cut-in", "fhr temp drop", "fhr final"])
        final = draws[-1]
        self.assertIsNone(final.temp_drop_f)
        self.assertEqual(final.expected_draw_seconds, 3600.0)
        self.assertGreaterEqual(final.offset_seconds, draws[1].offset_seconds + 3600)
        # The test ends when the final draw ends, not after another recovery.
        self.assertEqual(events[-1].offset_seconds, final.offset_seconds + 3600)

    def test_fhr_end_estimate_allows_for_longest_fhr_draw(self):
        events = self.load([("FHR Temp Drop", "00:10:00"), ("FHR Final", "TBD", {"max_draw_minutes": "10"})])
        final = next(event for event in events if event.draw_type == "fhr final")
        self.assertEqual(final.offset_seconds, 600 + 3600)
        self.assertEqual(events[-1].offset_seconds, final.offset_seconds + 3600)

    def test_fhr_final_requires_preceding_fhr_temp_drop(self):
        for draws in (
            [("FHR Final", "TBD")],
            [("Cut-in", "TBD"), ("FHR Final", "TBD")],
            [("Temp Drop", "00:10:00"), ("FHR Final", "TBD")],
        ):
            with self.subTest(draws=draws), self.assertRaisesRegex(ScheduleValidationError, "FHR Final must follow"):
                self.load(draws)

    def test_fhr_final_must_be_tbd_last_draw_with_tbd_end(self):
        with self.assertRaisesRegex(ScheduleValidationError, "FHR Final start time must be TBD"):
            self.load([("FHR Temp Drop", "00:10:00"), ("FHR Final", "01:10:00")])
        with self.assertRaisesRegex(ScheduleValidationError, "FHR Final must be the last water draw"):
            self.load([("FHR Temp Drop", "00:10:00"), ("FHR Final", "TBD"), ("FHR Temp Drop", "TBD")])
        with self.assertRaisesRegex(ScheduleValidationError, "requires a TBD test end"):
            self.load([("FHR Temp Drop", "00:10:00"), ("FHR Final", "TBD")], end="20:00:00")

    def test_fhr_final_rejects_temp_drop_values(self):
        with self.assertRaisesRegex(ScheduleValidationError, "FHR Final draws cannot contain"):
            self.load([("FHR Temp Drop", "00:10:00"), ("FHR Final", "TBD", {"temp_drop_f": "15"})])

    def test_fixed_volume_sequence_is_unchanged(self):
        events = self.load([("Volume", "00:10:00"), ("Volume", "00:20:00")], end="01:00:00")
        self.assertFalse(events[-1].dependent_end)
