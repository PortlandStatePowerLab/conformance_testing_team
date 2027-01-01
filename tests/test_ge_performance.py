import csv
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from software.reporting.ge_performance import assess_ge
from software.runtime.fhr_cycle import GE_ID


class GridEmergencyTests(unittest.TestCase):
    def assess(self, modes, result="ok", end=None):
        samples = [dict(epoch=100 + i, mode=mode, current=2.0, watts=410) for i, mode in enumerate(modes)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with (root / "cta_events.csv").open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["timestamp_pacific", "event_id", "event", "result"])
                sent = datetime.fromtimestamp(100.5, timezone.utc).isoformat()
                writer.writerow([sent, GE_ID, "command_sent", "pending"])
                if result:
                    writer.writerow([sent, GE_ID, "command_completed", result])
            return assess_ge(root, 100, samples, end or samples[-1]["epoch"])

    def test_success_requires_separate_heating_evidence(self):
        report, warnings = self.assess(["element", "compressor", "fan", "standby"])
        self.assertFalse(warnings)
        self.assertEqual(report["Before GE power (W)"], 410)
        self.assertEqual(report["Before GE current (A)"], 2)
        self.assertEqual(report["First observed off after dispatch (s)"], 1.5)
        self.assertEqual(report["Heating assessment"], "Stopped and stayed off")

    def test_acknowledged_but_not_suppressed(self):
        for modes, expected in [(["element", "element"], "still observed"),
                                (["element", "fan", "compressor"], "restarted")]:
            report, warnings = self.assess(modes)
            self.assertEqual(report["Command result"], "ok")
            self.assertIn(expected, warnings[0])

    def test_command_warnings_independent_of_off_state(self):
        for result in ("nak", None):
            report, warnings = self.assess(["fan", "standby"], result)
            self.assertEqual(report["Heating assessment"], "Already off and stayed off")
            self.assertIn("acknowledged", warnings[0])
            self.assertNotIn("First observed off after dispatch (s)", report)

    def test_no_post_draw_readings_used_and_missing_data_is_inconclusive(self):
        report, warnings = self.assess(["compressor", "fan", "element"], end=101.5)
        self.assertFalse(warnings)
        self.assertEqual(report["Samples after dispatch"], 1)
        for modes, end in [(["compressor"], 100.8), (["element", "invalid", "fan"], 102),
                           (["element", "fan"], 109)]:
            report, warnings = self.assess(modes, end=end)
            self.assertTrue(warnings)
            self.assertEqual(report["Heating assessment"], "Inconclusive")
