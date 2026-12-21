import csv
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

from software.plots.state_verification_plot import (
    StateReport,
    load_verification_data,
    plot_state_verification,
    verification_status,
)


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)


class StateVerificationPlotTests(unittest.TestCase):
    def create_run(self, directory):
        write_csv(
            directory / "master_schedule.csv",
            ["enabled", "event_id", "event_type", "action", "expected_operational_states"],
            [
                ["TRUE", "alu_1", "cta", "advanced_load_up", "3|6"],
                ["TRUE", "shed_1", "cta", "shed", "2|4"],
                ["TRUE", "normal_1", "cta", "run_normal", "0|1"],
            ],
        )
        write_csv(
            directory / "cta_events.csv",
            ["timestamp_pacific", "event", "command", "result", "operational_state", "operational_state_name"],
            [
                ["2026-08-17T12:59:00-07:00", "operational_state", "query_operational_state", "received", "0", "Idle Normal"],
                ["2026-08-17T12:59:15-07:00", "intermediate_response", "advanced_load_up", "success", "", ""],
                ["2026-08-17T12:59:30-07:00", "operational_state", "query_operational_state", "received", "0", "Idle Normal"],
                ["2026-08-17T13:00:30-07:00", "operational_state", "query_operational_state", "received", "3", "Running Heightened"],
                ["2026-08-17T15:29:15-07:00", "application_ack", "shed", "ack", "", ""],
                ["2026-08-17T15:29:30-07:00", "operational_state", "query_operational_state", "received", "4", "Idle Curtailed"],
                ["2026-08-17T16:00:00-07:00", "application_ack", "run_normal", "ack", "", ""],
                ["2026-08-17T16:00:30-07:00", "operational_state", "query_operational_state", "received", "0", "Idle Normal"],
                ["2026-08-17T16:10:00-07:00", "application_ack", "run_normal", "ack", "", ""],
            ],
        )

    def test_loads_only_scheduled_acknowledgments(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            data = load_verification_data(directory)
            self.assertEqual([phase.name for phase in data.phases], ["ALU", "Shed", "Normal"])
            self.assertEqual(data.phases[0].expected_states, frozenset({3, 6}))
            self.assertEqual(
                data.verification_end,
                datetime(2026, 8, 17, 16, 10),
            )

    def test_repeated_shed_uses_each_completion_and_its_own_expected_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_csv(directory / "master_schedule.csv",
                      ["enabled", "event_id", "action", "expected_operational_states"], [
                          ["TRUE", "skipped", "shed", "0"],
                          ["TRUE", "first", "shed", "2"],
                          ["TRUE", "second", "shed", "4"],
                          ["TRUE", "third", "shed", "4"],
                      ])
            rows = [
                ("schedule_interrupted", "shed", "dispatch_unconfirmed", "skipped", "schedule", ""),
                ("application_ack", "shed", "ack", "", "device_response", ""),
                ("command_completed", "shed", "ok", "first", "schedule", ""),
                ("operational_state", "query_operational_state", "received", "", "device_response", "2"),
                ("command_completed", "shed", "ok", "unknown", "schedule", ""),
                ("command_completed", "load_up", "ok", "second", "schedule", ""),
                ("application_ack", "shed", "ack", "", "device_response", ""),
                ("command_completed", "shed", "ok", "second", "schedule", ""),
                ("operational_state", "query_operational_state", "received", "", "device_response", "4"),
                ("command_completed", "shed", "ok", "third", "schedule", ""),
                ("operational_state", "query_operational_state", "received", "", "device_response", "4"),
                ("command_completed", "run_normal", "ok", "", "shutdown", ""),
            ]
            write_csv(directory / "cta_events.csv",
                      ["timestamp_pacific", "event", "command", "result", "event_id", "source", "operational_state"],
                      [[f"2026-08-17T15:{i:02d}:00-07:00", *r] for i, r in enumerate(rows)])
            data = load_verification_data(directory)
            self.assertEqual([(p.event_id, p.timestamp.minute, p.expected_states) for p in data.phases],
                             [("first", 2, {2}), ("second", 7, {4}), ("third", 9, {4})])
            self.assertEqual([verification_status(r, data.phases) for r in data.reports], ["Pass"] * 3)
            self.assertEqual(data.verification_end, datetime(2026, 8, 17, 15, 11))
            figure, _ = plot_state_verification(directory)
            self.assertEqual(sum(t.get_text() == "Shed" for t in figure.axes[0].texts), 3)

    def test_identified_rejection_overrides_ack_and_ignores_delayed_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.create_run(directory)
            write_csv(directory / "cta_events.csv",
                      ["timestamp_pacific", "event", "command", "result", "event_id", "source", "operational_state"], [
                ["2026-08-17T15:00:00-07:00", "intermediate_response", "advanced_load_up", "success", "", "device_response", ""],
                ["2026-08-17T15:00:01-07:00", "command_completed", "advanced_load_up", "bad_value", "alu_1", "schedule", ""],
                ["2026-08-17T15:00:02-07:00", "verification_completed", "get_advanced_load_up", "ok", "alu_1", "automatic_delayed_readback", ""],
                ["2026-08-17T15:00:03-07:00", "operational_state", "query_operational_state", "received", "", "device_response", "3"],
            ])
            data = load_verification_data(directory)
            phase, = data.phases
            self.assertEqual((phase.event_id, phase.result), ("alu_1", "bad_value"))
            self.assertEqual(verification_status(data.reports[0], data.phases), "Fail")

    def test_completion_starts_grace_and_repeated_rejection_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_csv(directory / "master_schedule.csv",
                      ["enabled", "event_id", "action", "expected_operational_states"],
                      [["TRUE", "one", "shed", "2"], ["TRUE", "two", "shed", "4"]])
            write_csv(directory / "cta_events.csv",
                      ["timestamp_pacific", "event", "command", "result", "event_id", "operational_state"], [
                ["2026-08-17T15:00:00-07:00", "operational_state", "query_operational_state", "received", "", "0"],
                ["2026-08-17T15:00:30-07:00", "command_completed", "shed", "ok", "one", ""],
                ["2026-08-17T15:01:20-07:00", "operational_state", "query_operational_state", "received", "", "0"],
                ["2026-08-17T15:02:00-07:00", "command_completed", "shed", "application_nak", "two", ""],
                ["2026-08-17T15:02:01-07:00", "operational_state", "query_operational_state", "received", "", "4"],
                ["2026-08-17T15:03:00-07:00", "operational_state", "query_operational_state", "received", "", "4"],
            ])
            figure, _ = plot_state_verification(directory)
            labels = [t.get_text().replace("\n", " ") for t in figure.axes[2].texts]
            self.assertEqual(labels, ["No expectation", "Grace", "Fail"])

    def test_grace_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            data = load_verification_data(directory)
            phase = data.phases[0]
            self.assertEqual(
                verification_status(StateReport(phase.timestamp, 0, "Idle Normal"), data.phases),
                "Grace",
            )
            self.assertEqual(
                verification_status(StateReport(datetime(2026, 8, 17, 13, 0, 30), 3, "Running Heightened"), data.phases),
                "Pass",
            )
            self.assertEqual(
                verification_status(StateReport(datetime(2026, 8, 17, 13, 0, 30), 0, "Idle Normal"), data.phases),
                "Fail",
            )

    def test_short_intervals_show_codes_and_results_when_they_fit(self):
        from software.plots.state_verification_plot import ExpectedPhase, VerificationData
        start = datetime(2026, 11, 8, 12)
        data = VerificationData(
            (ExpectedPhase(start, "Load Up", frozenset({3, 6})),),
            tuple(StateReport(start + timedelta(seconds=seconds), code, name)
                  for seconds, code, name in (
                      (0, 6, "Idle Heightened"),
                      (90, 5, "SGD Error Condition"),
                      (120, 6, "Idle Heightened"),
                      (300, 6, "Idle Heightened"),
                  )),
        )
        with tempfile.TemporaryDirectory() as temporary, patch(
            "software.plots.state_verification_plot.load_verification_data", return_value=data
        ):
            figure, _ = plot_state_verification(temporary)
        reported = [text.get_text() for text in figure.axes[1].texts if text.get_visible()]
        results = [text.get_text() for text in figure.axes[2].texts if text.get_visible()]
        self.assertTrue(any(text.startswith("5") for text in reported))
        self.assertIn("Fail", results)
        self.assertIn("Pass", results)

    def test_saves_plot(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            output = directory / "states.png"
            figure, destination = plot_state_verification(directory, output_path=output)
            self.assertEqual(destination, output.resolve())
            self.assertTrue(output.is_file())
            self.assertEqual(len(figure.axes), 3)

    def test_rejected_scheduled_phase_is_preserved_and_fails_immediately(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_run(directory)
            write_csv(
                directory / "master_schedule.csv",
                ["enabled", "event_id", "event_type", "action", "expected_operational_states"],
                [
                    ["TRUE", "alu_1", "cta", "advanced_load_up", "3|6"],
                    ["TRUE", "shed_1", "cta", "shed", "2|4"],
                    ["TRUE", "alu_2", "cta", "advanced_load_up", "3|6"],
                    ["TRUE", "normal_1", "cta", "run_normal", "0|1"],
                ],
            )
            with (directory / "cta_events.csv").open("a", encoding="utf-8", newline="") as handle:
                csv.writer(handle).writerows([
                    ["2026-08-17T15:45:00-07:00", "command_completed", "advanced_load_up", "bad_value", "", ""],
                ])
            data = load_verification_data(directory)
            rejected = [phase for phase in data.phases if not phase.accepted]
            self.assertEqual([(phase.name, phase.result) for phase in rejected], [("ALU", "bad_value")])
            report = StateReport(rejected[0].timestamp, 3, "Running Heightened")
            self.assertEqual(verification_status(report, data.phases), "Fail")


if __name__ == "__main__":
    unittest.main()
