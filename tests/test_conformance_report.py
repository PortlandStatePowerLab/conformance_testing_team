import csv
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from software.reporting.conformance_report import (
    REPORT_FILENAME,
    RecordingWarning,
    SPREADSHEET_NS,
    build_commodity_summary,
    build_communication_summary,
    build_timeline,
    generate_conformance_report,
)


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)


class ConformanceReportTests(unittest.TestCase):
    def test_warning_and_ge_sheet(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.create_run(root)
            write_csv(root / "orchestrator_events.csv", ["event", "status", "details"], [
                ["ge_performance", "warning", '{"Heating assessment":"Heating restarted"}'],
                ["run_warning", "warning", '{"message":"Check GE response"}'],
                ["run_finished", "completed_with_warnings", "{}"],
            ])
            with zipfile.ZipFile(generate_conformance_report(root)) as book:
                self.assertIn(b"Grid Emergency", book.read("xl/workbook.xml"))
                sheet = b"".join(book.read(n) for n in book.namelist() if n.startswith("xl/worksheets/"))
                for value in (b"completed with warnings", b"Check GE response", b"Heating restarted"):
                    self.assertIn(value, sheet)

    def create_run(self, directory):
        write_csv(
            directory / "cta_events.csv",
            ["timestamp_pacific", "event_id", "event", "command", "result", "operational_state", "operational_state_name"],
            [
                ["2026-08-03T10:00:00-07:00", "", "controller_started", "controller", "started", "", ""],
                ["2026-08-03T10:00:01-07:00", "load_1", "command_sent", "load_up", "pending", "", ""],
                ["2026-08-03T10:00:02-07:00", "load_1", "command_completed", "load_up", "ok", "", ""],
                ["2026-08-03T10:00:03-07:00", "", "operational_state", "query_operational_state", "received", "3", "Running Heightened"],
                ["2026-08-03T10:01:03-07:00", "", "operational_state", "query_operational_state", "received", "3", "Running Heightened"],
                ["2026-08-03T10:02:03-07:00", "", "operational_state", "query_operational_state", "received", "1", "Running Normal"],
            ],
        )
        write_csv(
            directory / "power.csv",
            ["timestamp_pacific", "status", "record_reason", "voltage_rms", "current_rms", "real_power", "reactive_power", "apparent_power", "power_factor"],
            [
                ["2026-08-03T10:00:00.500-07:00", "ok", "initial_sample", "241.0", "1.8", "430", "40", "432", "0.99"],
                ["2026-08-03T10:01:00.500-07:00", "ok", "heartbeat", "241.0", "1.8", "430", "40", "432", "0.99"],
                ["2026-08-03T10:01:05.500-07:00", "ok", "power_change", "241.1", "0.1", "10", "5", "11", "0.90"],
                ["2026-08-03T10:01:06.500-07:00", "i2c_error", "i2c_error", "", "", "", "", "", ""],
            ],
        )
        water_rows = [
            [f"2026-08-03T10:00:{10 + index:02d}-07:00", f"{index / 10:.6f}", "3.123456", "50.00", "122.00", "20.00", "68.00", "22.00", "71.60"]
            for index in range(10)
        ]
        write_csv(
            directory / "water_draw_1.csv",
            ["timestamp_pacific", "accumulated_volume_gal", "flow_gpm", "hot_temp_c", "hot_temp_f", "cold_temp_c", "cold_temp_f", "ambient_temp_c", "ambient_temp_f"],
            water_rows,
        )
        write_csv(
            directory / "orchestrator_events.csv",
            ["timestamp_pacific", "event_id", "event", "status"],
            [
                ["2026-08-03T10:00:09-07:00", "water_draw_1", "water_draw_started", "started"],
                ["2026-08-03T10:00:20-07:00", "water_draw_1", "water_draw_completed", "ok"],
            ],
        )
        write_csv(
            directory / "cta_device_information.csv",
            ["timestamp_pacific", "manufacturer_id", "model_number"],
            [["2026-08-03T10:00:00-07:00", "1", "WH-Test"]],
        )
        write_csv(
            directory / "master_schedule.csv",
            ["enabled", "event_id", "time_after_start", "event_type", "action"],
            [["TRUE", "load_1", "00:00:00", "cta", "load_up"]],
        )
        write_csv(
            directory / "cta_commodity.csv",
            ["cumulative_electricity_Wh", "total_energy_storage_Wh", "present_energy_storage_Wh", "advanced_total_energy_storage_Wh", "advanced_present_energy_storage_Wh"],
            [["100", "4000", "300", "", ""], ["125", "4000", "250", "", ""]],
        )

    def test_timeline_filters_and_samples_water(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            timeline = build_timeline(directory)

        self.assertEqual(sum(row["event"] == "operational_state" for row in timeline), 3)
        self.assertEqual(sum(row["event"] == "command_sent" for row in timeline), 1)
        self.assertEqual(sum(row["event"] == "command_completed" for row in timeline), 1)
        self.assertFalse(any(row["timestamp_pacific"].endswith("10:01:00.500-07:00") for row in timeline))
        water = [row for row in timeline if row["flow_gpm"] != ""]
        self.assertEqual(len(water), 4)
        self.assertEqual([row["accumulated_volume_gal"] for row in water], [0.0, 0.4, 0.8, 0.9])
        timestamps = [row["timestamp_pacific"] for row in timeline]
        self.assertEqual(timestamps, sorted(timestamps))

    def test_timeline_includes_fhr_draw_release_trigger(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            write_csv(
                directory / "orchestrator_events.csv",
                ["timestamp_pacific", "event_id", "event", "status", "details"],
                [
                    ["2026-08-03T10:00:09-07:00", "water_draw_1", "water_draw_started", "started", "{}"],
                    ["2026-08-03T10:01:30-07:00", "water_draw_2", "element_on", "observed", "{}"],
                    ["2026-08-03T10:02:00-07:00", "water_draw_2", "draw_release", "released",
                     '{"trigger":"element_cut_out","temperature_condition":"assumed_not_measured"}'],
                ],
            )
            timeline = build_timeline(directory)

        releases = [row for row in timeline if row["event"] == "draw_release"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["command"], "water_draw_2")
        self.assertEqual(releases[0]["result"], "released (element_cut_out)")
        self.assertFalse(any(row["event"] == "element_on" for row in timeline))

    def test_commodity_is_reduced_to_summary_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            summary = {
                row["metric"]: row["value"]
                for row in build_commodity_summary(directory / "cta_commodity.csv")
            }

        self.assertEqual(summary["cumulative_electricity_change_Wh"], 25.0)
        self.assertEqual(summary["present_energy_storage_minimum_Wh"], 250.0)
        self.assertEqual(summary["present_energy_storage_maximum_Wh"], 300.0)
        self.assertEqual(summary["advanced_total_energy_storage_Wh"], "")

    def test_health_sheet_keeps_reopen_and_link_recovery_separate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            path = directory / "cta_events.csv"
            columns = ["timestamp_pacific", "event", "result", "details", "source", "event_id", "command"]
            signals = [
                ["communication_degraded", "port_lost", "link_failures=1"],
                ["serial_recovery", "disconnected", "attempts=0"],
                ["command_completed", "send_error", "", "schedule", "load_2", "load_up"],
                ["communication_lost", "silence_over_15_minutes", "link_failures=4 silence_ms=905000"],
                ["protocol_reset", "defaults_restored", ""],
                ["serial_recovery", "reopened", "attempts=12"],
                ["communication_restored", "link_nak", "link_failures=4 silence_ms=912000 trouble_ms=910500"],
                ["response_missing", "timeout", "reply_timeouts=1"],
                ["communication_summary", "response_unresolved", "reply_timeouts=2 response_gap_ms=32000"],
            ]
            write_csv(path, columns, [
                [f"2026-08-03T10:{index:02d}:00-07:00", *signal, *([""] * (6 - len(signal)))]
                for index, signal in enumerate(signals)
            ])
            link, action, application = build_communication_summary(path)
            self.assertEqual(link["category"], "Prolonged silence")
            self.assertEqual(link["status"], "Restored")
            self.assertEqual(link["return_signal"], "link_nak")
            self.assertEqual(link["protocol_reset"], "defaults_restored")
            self.assertEqual(link["reopen_attempts"], 12)
            self.assertEqual(link["silence_s"], 912)
            self.assertEqual(link["elapsed_s"], 910.5)
            self.assertEqual(link["failures"], 4)
            self.assertEqual(action["event_id"], "load_2")
            self.assertEqual(application["status"], "Unresolved at session end")
            self.assertEqual(application["elapsed_s"], 32)
            self.assertIn("communication_restored", [row["event"] for row in build_timeline(directory)])
            with zipfile.ZipFile(generate_conformance_report(directory)) as archive:
                self.assertIn(b"Communication Health", archive.read("xl/workbook.xml"))
                sheet = archive.read("xl/worksheets/sheet5.xml")
                for token in (b"load_2", b"send_error", b"910.5", b"Unresolved at session end"):
                    self.assertIn(token, sheet)

    def test_health_handles_truncated_and_restarted_sessions(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cta_events.csv"
            write_csv(path, ["event", "result", "details"], [
                ["response_missing", "timeout", "reply_timeouts=1"],
                ["communication_degraded", "no_ack", ""],
                ["response_restored", "application_success", "response_gap_ms=4000 reply_timeouts=1"],
                ["session_reset", "restarting", ""],
                ["communication_established", "link_ack", ""],
                ["communication_degraded", "send_error", "link_failures=1"],
                ["serial_recovery", "reopened", "attempts=1"],
            ])
            reply, first, second = build_communication_summary(path)
            self.assertEqual(reply["elapsed_s"], 4)
            self.assertEqual(first["status"], "No restoration recorded")
            self.assertEqual(second["category"], "Serial disconnect")
            self.assertEqual(second["status"], "No restoration recorded")
            self.assertNotIn("elapsed_s", second)
            write_csv(path, ["event", "result"], [["communication_established", "link_ack"]])
            self.assertEqual(build_communication_summary(path)[0]["status"], "No warnings recorded")
            write_csv(path, ["event", "result"], [["communication_summary", "no_contact"]])
            self.assertEqual(build_communication_summary(path)[0]["status"], "No contact observed")

    def test_scheduled_outcomes_during_link_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cta_events.csv"
            write_csv(path, ["event", "result", "source", "event_id", "command"], [
                ["communication_established", "link_ack", "controller", "", ""],
                ["command_sent", "pending", "schedule", "normal", "shed"],
                ["command_completed", "ok", "schedule", "normal", "shed"],
                ["command_sent", "pending", "schedule", "during", "load_up"],
                ["communication_degraded", "no_ack", "controller", "", ""],
                ["communication_restored", "link_ack", "controller", "", ""],
                ["command_completed", "ok", "schedule", "during", "load_up"],
                ["command_sent", "pending", "schedule", "unfinished", "run_normal"],
            ])
            during, warning, unfinished = build_communication_summary(path)
            self.assertEqual(during["event_id"], "during")
            self.assertEqual(during["result"], "ok")
            self.assertEqual(warning["status"], "Restored")
            self.assertEqual(unfinished["status"], "No outcome recorded")

    def test_workbook_preserves_interruption_and_failed_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.create_run(directory)
            path = directory / "cta_events.csv"
            events = [
                ("shed1", "schedule_interrupted", "schedule", "shed", "dispatch_unconfirmed"),
                ("alu1", "command_sent", "schedule", "advanced_load_up", "pending"),
                ("alu1", "command_completed", "schedule", "advanced_load_up", "ok"),
                ("alu1", "verification_sent", "automatic_delayed_readback", "get_advanced_load_up", "pending"),
                ("alu1", "verification_completed", "automatic_delayed_readback", "get_advanced_load_up", "bad_value"),
                ("bit6", "verification_completed", "capability_readback", "device_information", "match"),
            ]
            write_csv(path, ["timestamp_pacific", "event_id", "event", "source", "command", "result"],
                      [[f"2026-08-03T10:00:0{i}-07:00", *row] for i, row in enumerate(events)])
            timeline = [row for row in build_timeline(directory) if row["event_id"] in {"alu1", "shed1", "bit6"}]
            self.assertEqual([(r["event"], r["result"]) for r in timeline],
                             [(e[1], e[4]) for e in events[:-1]])
            interrupted, verification = build_communication_summary(path)
            self.assertEqual(interrupted["status"], "Dispatch unconfirmed")
            self.assertEqual(verification["category"], "Advanced Load Up verification")
            self.assertEqual(verification["result"], "bad_value")
            with zipfile.ZipFile(generate_conformance_report(directory)) as archive:
                for n in (1, 5):
                    sheet = archive.read(f"xl/worksheets/sheet{n}.xml")
                    for token in (b"shed1", b"alu1", b"dispatch_unconfirmed", b"bad_value"):
                        self.assertIn(token, sheet)
                    self.assertNotIn(b"bit6", sheet)

    def test_verification_outcomes_use_the_get_event_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cta_events.csv"
            readback = "automatic_delayed_readback"
            get = "get_advanced_load_up"
            write_csv(path, ["event_id", "event", "source", "command", "result"], [
                ["one", "verification_sent", readback, get, "pending"],
                ["two", "verification_sent", readback, get, "pending"],
                ["two", "verification_completed", readback, get, "ok"],
                ["one", "command_exception", "schedule", get, "error"],
                ["three", "verification_sent", readback, get, "pending"],
                ["four", "schedule_interrupted", "schedule", get, "dispatch_unconfirmed"],
            ])
            rows = build_communication_summary(path)
            self.assertEqual([(r["event_id"], r.get("result")) for r in rows],
                             [("one", "error"), ("two", "ok"), ("three", None),
                              ("four", "dispatch_unconfirmed")])
            self.assertEqual(rows[2]["status"], "No outcome recorded")
            self.assertTrue(all(r["category"] == "Advanced Load Up verification" for r in rows))

    def test_recording_warning_in_workbook_once_even_without_link_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.create_run(directory)
            path = directory / "cta_events.csv"
            write_csv(path, ["timestamp_pacific", "event", "result"], [
                ["2026-12-19T12:00:00-08:00", "serial_recording_failed", "write_failed"],
                ["2026-12-19T12:01:00-08:00", "controller_stopped", "stopped"],
            ])
            (directory / "cta_controller.log").write_text("Serial frame recording failed at sequence 2: private/path\n")
            warning, = build_communication_summary(path)
            self.assertEqual(warning["first_observed_pacific"], "2026-12-19T12:00:00-08:00")
            with zipfile.ZipFile(generate_conformance_report(directory)) as archive:
                sheet = archive.read("xl/worksheets/sheet5.xml")
                self.assertEqual(sheet.count(b"Serial frame recording incomplete"), 1)
                self.assertIn(b"write_failed", sheet)
                self.assertNotIn(b"private/path", sheet)

    def test_recording_log_fallback_without_failure_event(self):
        for reason, (marker, _) in RecordingWarning.reasons.items():
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                warning = RecordingWarning(directory)
                self.assertFalse(warning.check_log())
                warning.path.write_bytes(b"x" * 65530 + marker[:8])
                self.assertFalse(warning.check_log())
                with warning.path.open("ab") as log:
                    log.write(marker[8:] + b"123\n")
                self.assertTrue(warning.check_log())
                self.assertFalse(warning.check_log())
                # The workbook still requires an event file for its timeline.
                write_csv(directory / "cta_events.csv", ["event", "result"], [["controller_started", "started"]])
                row, = build_communication_summary(directory / "cta_events.csv")
                self.assertEqual(row["result"], reason)
                self.assertEqual(row["status"], warning.message)

    def test_report_contains_four_named_sheets(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            report = generate_conformance_report(directory)
            self.assertEqual(report.name, REPORT_FILENAME)
            with zipfile.ZipFile(report) as archive:
                workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))

        names = [
            sheet.attrib["name"]
            for sheet in workbook.findall(f".//{{{SPREADSHEET_NS}}}sheet")
        ]
        self.assertEqual(names, ["Event Timeline", "Device Information", "Master Schedule", "Commodity Summary"])

    def test_device_information_report_filters_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            private_fields = ["vendor_id_hex", "manufacturer_id", "model_number",
                              "model_number_supported", "serial_number_redacted",
                              "serial_number_supported", "device_revision_hex", "firmware_year_raw",
                              "firmware_month_raw", "firmware_day_raw", "firmware_date",
                              "firmware_major", "firmware_minor"]
            write_csv(directory / "cta_device_information.csv",
                      ["equipment_id", "device_type_name", "capability_bitmap_hex"] + private_fields,
                      [["wh_public123", "Water Heater - Heat Pump", "000001C0"]
                       + ["sensitive-value"] * len(private_fields)])
            report = generate_conformance_report(directory)
            with zipfile.ZipFile(report) as archive:
                sheet = archive.read("xl/worksheets/sheet2.xml").decode("utf-8")
            for value in ("wh_public123", "Water Heater - Heat Pump", "000001C0"):
                self.assertIn(value, sheet)
            self.assertNotIn("sensitive-value", sheet)
            for field in private_fields:
                self.assertNotIn(field, sheet)


if __name__ == "__main__":
    unittest.main()
