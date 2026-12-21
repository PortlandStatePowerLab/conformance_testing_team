"""Characterization tests for schedule-parser error messages and TBD planning.

The messages are shown to operators in the schedule editor, so their exact
text is part of the contract.
"""

import csv
import tempfile
import unittest
from pathlib import Path

from software.scheduling.schedule_parser import (
    CUT_IN_RECOVERY_TIMEOUT_SECONDS,
    DRAW_EXTENDED_SCHEDULE_COLUMNS,
    FHR_ONE_HOUR_SECONDS,
    ScheduleValidationError,
    controller_outside_comm_mode,
    generate_cta_events,
    load_schedule,
)

COLUMNS = DRAW_EXTENDED_SCHEDULE_COLUMNS + ("automatic_outside_communication",)


def row(event_id, time, event_type, action, **values):
    base = {column: "" for column in COLUMNS}
    base.update(enabled="true", event_id=event_id, time_after_start=time,
                phase="event", event_type=event_type, action=action,
                automatic_outside_communication="TRUE")
    base.update(values)
    return base


def shed(time="00:00:00", **values):
    return row("shed_1", time, "cta", "shed", event_duration_minutes="max", **values)


def end(time="10:00:00", **values):
    return row("test_end", time, "test", "end", **values)


def draw(event_id, time, draw_type, **values):
    return row(event_id, time, "water_draw", "water_draw", draw_type=draw_type, **values)


def volume(event_id="draw_v", time="01:00:00", **values):
    return draw(event_id, time, "Volume", target_volume_gal="3", expected_flow_gpm="3", **values)


def temp_drop(event_id, time, draw_type="Temp Drop"):
    return draw(event_id, time, draw_type, temp_drop_f="15", max_draw_minutes="60")


class ScheduleFileTestCase(unittest.TestCase):
    def load(self, rows, columns=COLUMNS, extra_lines=""):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "schedule.csv"
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)
                handle.write(extra_lines)
            return load_schedule(path)

    def assertErrors(self, rows, expected, **kwargs):
        with self.assertRaises(ScheduleValidationError) as caught:
            self.load(rows, **kwargs)
        self.assertEqual(list(caught.exception.errors), expected)


class RowValidationMessageTests(ScheduleFileTestCase):
    def test_row_level_messages(self):
        cases = [
            (row("x", "00:00:00", "bogus", "shed"),
             "event_type must be one of ['cta', 'test', 'water_draw']"),
            (row("x", "00:00:00", "cta", "nope"), "unsupported CTA action 'nope'"),
            (row("x", "00:00:00", "cta", "outside_communication", event_duration_minutes="5"),
             "Outside Communication cannot contain duration, advanced values, or expected states"),
            (row("x", "00:00:00", "cta", "advanced_load_up", event_duration_minutes="5"),
             "advanced_load_up requires event_duration_minutes, advanced_value, and advanced_units"),
            (row("x", "00:00:00", "cta", "advanced_load_up", event_duration_minutes="5",
                 advanced_value="1", advanced_units="kwh"),
             "advanced_units must be one of 1_wh, 10_wh, 100_wh, 1000_wh"),
            (row("x", "00:00:00", "cta", "advanced_load_up", event_duration_minutes="5",
                 advanced_value="70000", advanced_units="1_wh"),
             "advanced_value must be between 1 and 65534"),
            (row("x", "00:00:00", "cta", "shed"), "Basic DR CTA events require event_duration_minutes"),
            (row("x", "00:00:00", "cta", "shed", event_duration_minutes="5", advanced_value="1"),
             "Basic DR CTA events cannot contain advanced load-up values"),
            (row("x", "00:00:00", "cta", "shed", event_duration_minutes="5", target_volume_gal="1"),
             "CTA events cannot contain water-draw values"),
            (row("x", "00:00:00", "cta", "shed", event_duration_minutes="5",
                 expected_operational_states="2|2"),
             "expected_operational_states cannot contain duplicates"),
            (row("x", "00:00:00", "water_draw", "shed"), "water_draw action must be 'water_draw'"),
            (draw("x", "00:00:00", "Volume", event_duration_minutes="5"),
             "water draws cannot contain CTA argument or expectation values"),
            (draw("x", "00:00:00", "splash"),
             "draw_type must be Volume, Cut-in, Temp Drop, FHR Temp Drop, or FHR Final"),
            (draw("x", "00:00:00", "Volume", target_volume_gal="3"),
             "Volume draws require target_volume_gal and expected_flow_gpm"),
            (draw("x", "00:00:00", "Volume", target_volume_gal="3", expected_flow_gpm="3",
                  max_draw_minutes="3"),
             "Volume draws cannot contain Temp Drop values"),
            (draw("x", "00:00:00", "Volume", target_volume_gal="0", expected_flow_gpm="3"),
             "target_volume_gal must be a finite number greater than zero"),
            (draw("x", "00:00:00", "FHR Temp Drop", target_volume_gal="3"),
             "FHR Temp Drop draws cannot contain Volume draw values"),
            (draw("x", "00:00:00", "Temp Drop", temp_drop_f="3"),
             "Temp Drop draws require temp_drop_f and max_draw_minutes"),
            (draw("x", "00:00:00", "FHR Final", temp_drop_f="3"),
             "FHR Final draws cannot contain target volume, expected flow, or Temp Drop values"),
            (draw("x", "00:00:00", "FHR Final"), "FHR Final draws require max_draw_minutes"),
            (draw("x", "00:00:00", "Cut-in"), "Cut-in draws require max_draw_minutes"),
            (row("x", "00:00:00", "test", "stop"), "test action must be 'end'"),
            (row("x", "00:00:00", "test", "end", notes="ok", max_draw_minutes="1"),
             "test end cannot contain CTA or water-draw values"),
            (row("", "00:00:00", "test", "end"), "event_id is required"),
            (row("x", "00:00:00", "test", "end", enabled="maybe"), "must be true/false, yes/no, or 1/0"),
            (row("x", "1:00", "test", "end"), "must use HH:MM:SS with nonnegative whole numbers"),
            (row("x", "00:60:00", "test", "end"), "minutes and seconds must each be between 00 and 59"),
        ]
        for bad_row, message in cases:
            with self.subTest(message=message):
                self.assertErrors([bad_row], [
                    f"row 2: {message}",
                    "schedule must contain exactly one enabled test end event",
                ])

    def test_column_layout_errors(self):
        columns = COLUMNS[:5]
        with self.assertRaises(ScheduleValidationError) as caught:
            self.load([], columns=columns)
        self.assertTrue(caught.exception.errors[0].startswith("CSV columns must exactly match: enabled,event_id,"))
        self.assertEqual(caught.exception.errors[1], "found: " + ",".join(columns))

    def test_trailing_data_and_duplicate_ids(self):
        rows = [shed(), end()]
        extra = "true,test_end,10:00:00,event,,test,end,,,,,,,,,,,TRUE,surprise\n"
        self.assertErrors(rows, ["row 4: unexpected trailing column data: surprise"], extra_lines=extra)
        self.assertErrors([shed(), row("shed_1", "00:10:00", "cta", "shed", event_duration_minutes="5"), end()],
                          ["row 3: duplicate event_id 'shed_1' (first used on row 2)"])


class ScheduleRuleMessageTests(ScheduleFileTestCase):
    def test_outside_communication_mode_rules(self):
        self.assertErrors(
            [shed(automatic_outside_communication="FALSE"), end()],
            ["automatic_outside_communication must be the same on every schedule row"],
        )
        self.assertErrors(
            [row("oc", "00:00:00", "cta", "outside_communication"), end()],
            ["Manual Outside Communication events require automatic_outside_communication=FALSE"],
        )
        events = self.load([
            row("oc", "00:00:00", "cta", "outside_communication", automatic_outside_communication="FALSE"),
            end(automatic_outside_communication="FALSE"),
        ])
        self.assertEqual(controller_outside_comm_mode(events), "manual")

    def test_cut_in_rules(self):
        self.assertErrors([shed(), draw("c", "00:10:00", "Cut-in", max_draw_minutes="5"),
                           temp_drop("t", "TBD"), end("TBD")],
                          ["row 3: Cut-in start time must be TBD"])
        self.assertErrors([draw("c", "TBD", "Cut-in", max_draw_minutes="5"), temp_drop("t", "TBD"), end("TBD")],
                          ["row 2: Cut-in requires an enabled CTA command"])
        self.assertErrors([shed(), draw("c", "TBD", "Cut-in", max_draw_minutes="5"), end()],
                          ["row 3: Cut-in requires a following TBD Volume or Temp Drop draw"])
        self.assertErrors([shed(), volume(), draw("c", "TBD", "Cut-in", max_draw_minutes="5"),
                           temp_drop("t", "TBD"), end("TBD")],
                          ["row 4: Cut-in is allowed only as the first water draw"])

    def test_tbd_draw_and_end_rules(self):
        self.assertErrors([shed(), volume(time="TBD"), end()],
                          ["row 3: TBD draws require a preceding draw; TBD Volume requires Cut-in, Temp Drop, or FHR Temp Drop"])
        self.assertErrors([shed(), temp_drop("t", "01:00:00"), volume("v", "05:00:00"), end()],
                          ["row 4: draws following Cut-in, Temp Drop, or FHR Temp Drop, and subsequent Temp Drop draws, must use TBD"])
        self.assertErrors([row("s", "TBD", "cta", "shed", event_duration_minutes="5"), end()],
                          ["row 2: unsupported TBD start time"])
        self.assertErrors([shed(), volume(), end("TBD")],
                          ["TBD test end requires a final Temp Drop, FHR Temp Drop, FHR Final, or TBD Volume draw",
                           "enabled events cannot occur after the test end event"])
        self.assertErrors([shed(), volume("v", "11:00:00"), end()],
                          ["enabled events cannot occur after the test end event"])
        self.assertErrors([shed(), volume("a", "01:00:00"), volume("b", "01:00:30"), end()],
                          ["water draws 'a' and 'b' overlap at their expected flow rates"])

    def test_fhr_rules(self):
        self.assertErrors([shed(), temp_drop("f1", "TBD", "FHR Temp Drop"), end()],
                          ["row 3: the first FHR Temp Drop draw requires a fixed start time; "
                           "later FHR Temp Drop draws start at the first heater cut-out"])
        self.assertErrors([shed(), temp_drop("f1", "01:00:00", "FHR Temp Drop"),
                           temp_drop("f2", "05:00:00", "FHR Temp Drop"), end()],
                          ["row 4: FHR Temp Drop draws after another draw must use TBD"])
        self.assertErrors([shed(), volume(), draw("ff", "TBD", "FHR Final", max_draw_minutes="5"), end("TBD")],
                          ["row 4: FHR Final must follow an FHR Temp Drop draw",
                           # The unresolved TBD end keeps its -1 placeholder offset.
                           "enabled events cannot occur after the test end event"])
        self.assertErrors([shed(), temp_drop("f1", "01:00:00", "FHR Temp Drop"),
                           draw("ff", "05:00:00", "FHR Final", max_draw_minutes="5"), end("TBD")],
                          ["row 4: FHR Final start time must be TBD"])
        self.assertErrors([shed(), temp_drop("f1", "01:00:00", "FHR Temp Drop"),
                           draw("ff", "TBD", "FHR Final", max_draw_minutes="5"), end()],
                          ["a schedule with FHR Final requires a TBD test end (the test ends after the final draw)"])

    def test_fhr_planning_estimates(self):
        events = self.load([
            shed(),
            temp_drop("f1", "01:00:00", "FHR Temp Drop"),
            temp_drop("f2", "TBD", "FHR Temp Drop"),
            draw("ff", "TBD", "FHR Final", max_draw_minutes="90"),
            end("TBD"),
        ])
        by_id = {event.event_id: event for event in events}
        self.assertEqual(by_id["ff"].offset_seconds,
                         max(3600 + FHR_ONE_HOUR_SECONDS, by_id["f2"].offset_seconds + 3600))
        self.assertEqual(by_id["test_end"].offset_seconds, by_id["ff"].offset_seconds + 90 * 60)

    def test_tbd_volume_estimate_after_temp_drop(self):
        events = self.load([shed(), temp_drop("t", "01:00:00"), volume("v", "TBD"), end("TBD")])
        by_id = {event.event_id: event for event in events}
        self.assertEqual(by_id["v"].offset_seconds,
                         3600 + 3600 + CUT_IN_RECOVERY_TIMEOUT_SECONDS + 30 * 60)
        self.assertEqual(by_id["test_end"].offset_seconds,
                         by_id["v"].offset_seconds + 60 + CUT_IN_RECOVERY_TIMEOUT_SECONDS + 60 * 60)

    def test_generated_cta_events_are_sorted_with_duration_fields(self):
        events = self.load([
            row("lu", "00:30:00", "cta", "load_up", event_duration_minutes="60"),
            shed(),
            end(),
        ])
        generated = generate_cta_events(events)
        self.assertEqual([event.event_id for event in generated], ["shed_1", "lu"])
        self.assertEqual((generated[0].duration_byte, generated[0].requested_duration_seconds), (0, None))
        self.assertEqual(
            (generated[1].duration_byte, generated[1].requested_duration_seconds,
             generated[1].represented_duration_seconds),
            (43, 3600, 3698),
        )


if __name__ == "__main__":
    unittest.main()
