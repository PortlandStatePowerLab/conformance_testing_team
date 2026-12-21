"""First-cut-out release logic for FHR Temp Drop draws."""

import unittest

from software.runtime.draw_recovery import OBSERVATION_SECONDS, RECOVERY_TIMEOUT_SECONDS
from software.runtime.first_cut_out_release import (
    CUT_OUT_DEBOUNCE_SECONDS,
    FirstCutOutRelease,
)

ELEMENT = 5400.0
COMPRESSOR = 380.0


class FirstCutOutReleaseTests(unittest.TestCase):
    def test_element_cut_out_releases_after_debounce(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        self.assertEqual(release.phase, "heating")
        release.observe_power(COMPRESSOR, 600.0)
        self.assertIsNone(release.action(600.0 + CUT_OUT_DEBOUNCE_SECONDS - 0.1))
        self.assertEqual(release.action(600.0 + CUT_OUT_DEBOUNCE_SECONDS), "next_draw")
        self.assertEqual(release.trigger, "element_cut_out")
        events = release.pop_events()
        self.assertEqual([name for name, _ in events], ["element_on", "element_cut_out", "released"])
        self.assertEqual(events[1][1], {"power_before_watts": ELEMENT, "power_after_watts": COMPRESSOR})
        self.assertEqual(release.pop_events(), [])

    def test_element_cut_out_is_only_logged_when_element_release_is_disabled(self):
        release = FirstCutOutRelease(0.0, element_release=False)
        release.observe_power(ELEMENT, 10.0)
        release.observe_power(COMPRESSOR, 600.0)
        self.assertIsNone(release.action(600.0 + CUT_OUT_DEBOUNCE_SECONDS))
        self.assertEqual(release.phase, "heating")
        release.observe_state(1, 700.0)
        release.observe_state(0, 9000.0)
        self.assertEqual(release.action(9000.0), "next_draw")
        self.assertEqual(release.trigger, "compressor_cut_out")
        self.assertEqual([name for name, _ in release.pop_events()], ["element_on", "element_cut_out", "released"])

    def test_short_dip_does_not_release(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        release.observe_power(COMPRESSOR, 100.0)
        release.observe_power(ELEMENT, 102.0)
        self.assertIsNone(release.action(110.0))
        release.observe_power(COMPRESSOR, 200.0)
        self.assertEqual(release.action(200.0 + CUT_OUT_DEBOUNCE_SECONDS), "next_draw")

    def test_power_between_thresholds_restarts_debounce(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        release.observe_power(COMPRESSOR, 100.0)
        release.observe_power(2000.0, 103.0)
        self.assertIsNone(release.action(106.0))
        release.observe_power(COMPRESSOR, 104.0)
        self.assertIsNone(release.action(108.0))
        self.assertEqual(release.action(109.0), "next_draw")

    def test_invalid_power_restarts_debounce(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        release.observe_power(COMPRESSOR, 100.0)
        release.observe_power(None, 102.0)
        self.assertIsNone(release.action(106.0))
        release.observe_power(COMPRESSOR, 107.0)
        self.assertEqual(release.action(107.0 + CUT_OUT_DEBOUNCE_SECONDS), "next_draw")

    def test_stale_power_blocks_release(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        release.observe_power(COMPRESSOR, 100.0)
        self.assertIsNone(release.action(300.0))
        self.assertEqual(release.phase, "heating")

    def test_compressor_cut_out_releases_when_element_never_runs(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(COMPRESSOR, 10.0)
        release.observe_state(1, 30.0)
        self.assertEqual(release.phase, "heating")
        release.observe_state(0, 9000.0)
        self.assertEqual(release.action(9000.0), "next_draw")
        self.assertEqual(release.trigger, "compressor_cut_out")
        self.assertFalse(release.element_seen)

    def test_idle_before_heating_does_not_release(self):
        release = FirstCutOutRelease(0.0)
        release.observe_state(0, 30.0)
        self.assertIsNone(release.action(30.0))
        self.assertEqual(release.phase, "waiting_for_heat")

    def test_no_heating_within_observation_window_ends_test(self):
        release = FirstCutOutRelease(0.0)
        release.observe_state(0, OBSERVATION_SECONDS)
        self.assertEqual(release.action(OBSERVATION_SECONDS), "end_test")

    def test_heating_timeout_raises(self):
        release = FirstCutOutRelease(0.0)
        release.observe_power(ELEMENT, 10.0)
        with self.assertRaises(TimeoutError):
            release.action(10.0 + RECOVERY_TIMEOUT_SECONDS)

    def test_no_fresh_data_eventually_raises(self):
        release = FirstCutOutRelease(0.0)
        self.assertIsNone(release.action(OBSERVATION_SECONDS))
        with self.assertRaises(TimeoutError):
            release.action(OBSERVATION_SECONDS + RECOVERY_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
