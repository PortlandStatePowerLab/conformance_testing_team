"""Run-directory series and statistics for the GUI Live and Data pages."""

import csv
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from software.gui.run_data import CsvTail, RunData, load_run, parse_timestamp
from software.monitoring.water_draw_monitor import CSV_COLUMNS as WATER_COLUMNS
from software.monitoring.wh_power_monitor import CSV_COLUMNS as POWER_COLUMNS

CTA_COLUMNS = ["timestamp_pacific", "event_id", "event", "direction", "command", "result", "operational_state"]
COMMODITY_COLUMNS = ["timestamp_pacific", "present_energy_storage_Wh", "advanced_present_energy_storage_Wh"]
ORCHESTRATOR_COLUMNS = ["timestamp_pacific", "test_elapsed_seconds", "event_id", "event", "status", "details"]


def ts(minute, second=0):
    return f"2026-11-20T13:{minute:02d}:{second:02d}.000-08:00"


def epoch(minute, second=0):
    return datetime(2026, 11, 20, 13, minute, second, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


def write(path, columns, rows, mode="w"):
    with path.open(mode, newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        if mode == "w":
            writer.writeheader()
        writer.writerows(rows)


class RunDataTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.run = Path(self.temporary.name) / "FHR-Test_2026_11_20_131500_PST"
        self.run.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def create_run(self):
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(0), event="test_started", status="ok", details="{}"),
            dict(timestamp_pacific=ts(10), event_id="draw_a", event="water_draw_started", status="started",
                 details=json.dumps({"draw_type": "fhr temp drop", "temp_drop_f": 15})),
            dict(timestamp_pacific=ts(12), event_id="draw_a", event="water_draw_completed", status="ok", details="{}"),
            dict(timestamp_pacific=ts(20), event_id="draw_b", event="draw_release", status="released",
                 details=json.dumps({"trigger": "element_cut_out", "temperature_condition": "assumed_not_measured"})),
        ])
        write(self.run / "power.csv", POWER_COLUMNS, [
            dict(timestamp_pacific=ts(0), status="ok", real_power="1000"),
            dict(timestamp_pacific=ts(30), status="i2c_error", real_power=""),
            dict(timestamp_pacific=ts(31), status="ok", real_power="5400"),
        ])
        write(self.run / "cta_events.csv", CTA_COLUMNS, [
            dict(timestamp_pacific=ts(0, 30), event="operational_state", operational_state="1"),
            dict(timestamp_pacific=ts(1), event_id="load_up_1", event="command_completed", command="load_up", result="ok"),
            dict(timestamp_pacific=ts(2), event="command_completed", command="outside_communication1", result="ok"),
            dict(timestamp_pacific=ts(3), event="link_nak"),
        ])
        write(self.run / "cta_commodity.csv", COMMODITY_COLUMNS, [
            dict(timestamp_pacific="2026-11-20 13:05:00", present_energy_storage_Wh="525", advanced_present_energy_storage_Wh=""),
        ])
        write(self.run / "draw_a.csv", WATER_COLUMNS, [
            dict(event_id="draw_a", timestamp_pacific=ts(10), status="drawing", accumulated_volume_gal="0",
                 flow_gpm="3.0", hot_temp_f="80", cold_temp_f="60", ambient_temp_f="70"),
            dict(event_id="draw_a", timestamp_pacific=ts(11), status="drawing", accumulated_volume_gal="3",
                 flow_gpm="3.0", hot_temp_f="125", cold_temp_f="60", ambient_temp_f="70"),
            dict(event_id="draw_a", timestamp_pacific=ts(12), status="completed",
                 stop_reason="temperature_threshold_reached", accumulated_volume_gal="6",
                 hot_temp_f="110", flow_gpm="3.0"),
        ])  # Named "<event_id>.csv" like the runner, not water_draw_*.csv.

    def test_timestamps_with_and_without_offset(self):
        self.assertEqual(parse_timestamp(ts(5)), epoch(5))
        self.assertEqual(parse_timestamp("2026-11-20 13:05:00"), epoch(5))
        self.assertEqual(parse_timestamp("2026-11-20T21:05:00Z"), epoch(5))
        self.assertIsNone(parse_timestamp("not a time"))
        self.assertIsNone(parse_timestamp(""))

    def test_csv_tail_waits_for_complete_lines(self):
        path = self.run / "growing.csv"
        path.write_text("a,b\n1,2\n3,", encoding="utf-8")
        tail = CsvTail(path)
        self.assertEqual(tail.read_new(), [{"a": "1", "b": "2"}])
        with path.open("a", encoding="utf-8") as handle:
            handle.write("4\n")
        self.assertEqual(tail.read_new(), [{"a": "3", "b": "4"}])
        self.assertEqual(tail.read_new(), [])

    def test_whole_run_series_and_statistics(self):
        self.create_run()
        data = load_run(self.run)

        self.assertEqual(data.series["power_w"], [[epoch(0), 1000.0], [epoch(30), None], [epoch(31), 5400.0]])
        self.assertEqual(data.series["operational_state"], [[epoch(0, 30), 1]])
        self.assertEqual(data.series["energy_take_wh"], [[epoch(5), 525.0]])
        # Two samples, then a gap marker from the closing row; its repeated reading is not plotted.
        self.assertEqual(data.series["hot_temp_f"], [[epoch(10), 80.0], [epoch(11), 125.0], [epoch(12), None]])

        stats = data.statistics()
        self.assertEqual(stats["elapsed_seconds"], epoch(31) - epoch(0))
        self.assertEqual(stats["heater"]["operational_state"]["name"], "Running Normal")
        self.assertEqual(stats["heater"]["power"]["source"], "element")
        # 1000 W for 30 min; the i2c_error interval is not counted.
        self.assertAlmostEqual(stats["heater"]["energy_used_kwh"], 0.5)
        self.assertEqual(stats["cta"]["commands"], 2)
        self.assertEqual(stats["cta"]["link_naks"], 1)
        self.assertEqual(stats["cta"]["last_command"]["command"], "load_up")
        self.assertEqual(stats["cta"]["last_outside_communication"]["t"], epoch(2))

        draws = {draw["event_id"]: draw for draw in stats["draws"]}
        self.assertEqual(draws["draw_a"]["draw_type"], "fhr temp drop")
        self.assertEqual(draws["draw_a"]["volume_gal"], 6.0)
        self.assertEqual(draws["draw_a"]["peak_hot_f"], 125.0)
        self.assertEqual(draws["draw_a"]["stop_reason"], "temperature_threshold_reached")
        self.assertEqual(draws["draw_a"]["duration_seconds"], 120.0)
        self.assertEqual(draws["draw_b"]["release"]["trigger"], "element_cut_out")
        self.assertIsNone(stats["active_draw"])
        labels = [event["label"] for event in data.events]
        self.assertIn("released (element cut out)", labels)
        self.assertIn("load up: ok", labels)
        self.assertNotIn("outside communication1: ok", labels)

    def test_incremental_updates_return_only_new_points(self):
        self.create_run()
        data = RunData(self.run)
        data.update()
        appended, cursor = data.points_since(None)
        self.assertEqual(len(appended["power_w"]), 3)

        write(self.run / "power.csv", POWER_COLUMNS, [dict(timestamp_pacific=ts(32), status="ok", real_power="380")], mode="a")
        data.update()
        appended, cursor = data.points_since(cursor)
        self.assertEqual(appended["power_w"], [[epoch(32), 380.0]])
        self.assertEqual(appended["hot_temp_f"], [])
        self.assertEqual(data.statistics()["heater"]["power"]["source"], "compressor")

    def test_active_draw_and_live_staleness_warnings(self):
        self.create_run()
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(40), event_id="draw_b", event="water_draw_started", status="started", details="{}"),
        ], mode="a")
        stats = load_run(self.run).statistics(now=epoch(45))
        self.assertEqual(stats["active_draw"]["event_id"], "draw_b")
        self.assertEqual(len(stats["warnings"]), 2)
        self.assertEqual(stats["elapsed_seconds"], epoch(45) - epoch(0))

    def test_finished_run_has_no_staleness_warnings(self):
        self.create_run()
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(50), event="run_finished", status="completed", details="{}"),
        ], mode="a")
        stats = load_run(self.run).statistics(now=epoch(59))
        self.assertEqual(stats["finished"]["status"], "completed")
        self.assertEqual(stats["warnings"], [])
        self.assertEqual(stats["elapsed_seconds"], epoch(50) - epoch(0))

    def test_water_series_stay_in_time_order_with_ten_or_more_draws(self):
        for name, minute in (("water_draw_10", 40), ("water_draw_2", 20)):
            write(self.run / f"{name}.csv", WATER_COLUMNS, [
                dict(event_id=name, timestamp_pacific=ts(minute), status="drawing", hot_temp_f="120"),
            ])
        times = [point[0] for point in load_run(self.run).series["hot_temp_f"]]
        self.assertEqual(times, sorted(times))

    def test_doe_draw_values_use_samples_from_fifteen_seconds(self):
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(10), event_id="fhr_1", event="water_draw_started", status="started", details="{}"),
        ])
        samples = [(0, "80", "58"), (10, "126", "58"), (15, "120", "57"), (20, "124", "59"), (30, "110", "58")]
        write(self.run / "fhr_1.csv", WATER_COLUMNS, [
            dict(event_id="fhr_1", timestamp_pacific=ts(10, second), draw_elapsed_seconds=str(second),
                 status="drawing", hot_temp_f=hot, cold_temp_f=cold, accumulated_volume_gal=str(second / 20))
            for second, hot, cold in samples
        ] + [dict(event_id="fhr_1", timestamp_pacific=ts(10, 31), status="completed",
                  stop_reason="temperature_threshold_reached", accumulated_volume_gal="1.55", hot_temp_f="110")])
        draw = load_run(self.run).statistics()["draws"][0]
        self.assertEqual(draw["t_max_f"], 124.0)   # 126 F at 10 s is before DOE recording starts
        self.assertEqual(draw["t_min_f"], 110.0)
        self.assertAlmostEqual(draw["t_del_f"], (120 + 124 + 110) / 3)
        self.assertAlmostEqual(draw["inlet_avg_f"], (57 + 59 + 58) / 3)
        self.assertEqual(draw["volume_gal"], 1.55)

    def test_fhr_final_draw_reports_cut_off_and_credit(self):
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(10), event_id="final", event="draw_release", status="released",
                 details=json.dumps({"trigger": "fhr_one_hour", "stop_temp_f": 107.5})),
            dict(timestamp_pacific=ts(10), event_id="final", event="water_draw_started", status="started",
                 details=json.dumps({"draw_type": "fhr final", "stop_temp_f": 107.5})),
            dict(timestamp_pacific=ts(11), event_id="final", event="water_draw_completed", status="ok", details="{}"),
        ])
        for credit in (True, False):
            with self.subTest(credit=credit):
                (self.run / "final.log").write_text(
                    "WATER_DRAW_STOPPED " + json.dumps({"stop_temp_f": 107.5, "exceeded_cutoff_in_min_run": credit}) + "\n")
                draw = load_run(self.run).statistics()["draws"][0]
                self.assertEqual(draw["draw_type"], "fhr final")
                self.assertEqual(draw["cut_off_f"], 107.5)
                self.assertIs(draw["final_credit"], credit)
                self.assertEqual(draw["release"]["trigger"], "fhr_one_hour")

    def test_live_automatic_fhr_status_and_cutoff(self):
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(1), event="fhr_heating", status="fan"),
            dict(timestamp_pacific=ts(1), event="fhr_countdown", status="waiting", details='{"remaining":300}'),
            dict(timestamp_pacific=ts(6), event="draw_release", event_id="water_draw_2", status="released"),
            dict(timestamp_pacific=ts(6), event="water_draw_started", event_id="water_draw_2", status="started",
                 details='{"draw_type":"temp drop","temp_drop_f":15}'),
            dict(timestamp_pacific=ts(6), event="fhr_ge", status="scheduled"),
        ])
        write(self.run / "water_draw_2.csv", WATER_COLUMNS, [
            dict(event_id="water_draw_2", timestamp_pacific=ts(6, second), draw_elapsed_seconds=str(second),
                 status="drawing", hot_temp_f=hot) for second, hot in [(15, 120), (16, 130), (20, 121)]
        ])
        stats = load_run(self.run).statistics()
        self.assertEqual(stats["fhr"], {"mode": "fan", "release_at": None, "ge": "scheduled"})
        self.assertEqual(stats["active_draw"]["peak_cutoff"], 106)

    def test_saved_grid_emergency_warning(self):
        write(self.run / "orchestrator_events.csv", ORCHESTRATOR_COLUMNS, [
            dict(timestamp_pacific=ts(1), event="ge_performance", status="warning",
                 details='{"Heating assessment":"Heating restarted"}'),
            dict(timestamp_pacific=ts(1), event="run_warning", status="warning", details='{"message":"Check heating"}'),
            dict(timestamp_pacific=ts(1), event="run_finished", status="completed_with_warnings", details="{}"),
        ])
        stats = load_run(self.run).statistics()
        self.assertEqual(stats["warnings"], ["Check heating"])
        self.assertEqual(stats["ge_performance"]["Heating assessment"], "Heating restarted")
        self.assertEqual(stats["finished"]["status"], "completed_with_warnings")

    def test_empty_directory_is_not_an_error(self):
        stats = load_run(self.run).statistics()
        self.assertIsNone(stats["elapsed_seconds"])
        self.assertEqual(stats["draws"], [])
        self.assertIsNone(stats["heater"]["power"])


if __name__ == "__main__":
    unittest.main()
