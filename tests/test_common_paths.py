"""Pin the shared repository path defaults and their runner re-exports."""

import unittest
from pathlib import Path

from software import conformance_test_runner as runner
from software.common import paths

REPOSITORY = Path(__file__).resolve().parents[1]
EXPECTED = {
    "SOFTWARE_DIRECTORY": REPOSITORY / "software",
    "CONFORMANCE_REPOSITORY": REPOSITORY,
    "ROOT_DIRECTORY": REPOSITORY.parent,
    "DEFAULT_MASTER_SCHEDULE": REPOSITORY / "software" / "schedules" / "conformance_test_schedule_main.xlsx",
    "DEFAULT_CANONICAL_SCHEDULE": REPOSITORY / "software" / "schedules" / "conformance_test_schedule.csv",
    "DEFAULT_RESULTS_ROOT": REPOSITORY / "saved_data" / "conformance_runs",
    "DEFAULT_EQUIPMENT_DIRECTORY": REPOSITORY / "saved_data" / "private" / "equipment",
    "DEFAULT_CALIBRATION_DIRECTORY": REPOSITORY / "saved_data" / "calibration",
    "DEFAULT_CTA_DIRECTORY": REPOSITORY.parent / "cta_2045_controller" / "dcs" / "controller",
    "DEFAULT_CTA_BINARY": REPOSITORY.parent / "cta_2045_controller" / "dcs" / "build" / "debug" / "cta2045_controller",
    "DEFAULT_CTA_SCHEDULE": REPOSITORY.parent / "cta_2045_controller" / "dcs" / "controller" / "schedule.csv",
}


class CommonPathsTests(unittest.TestCase):
    def test_path_values(self):
        for name, expected in EXPECTED.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(paths, name), expected)

    def test_runner_reexports_paths(self):
        for name in EXPECTED:
            with self.subTest(name=name):
                self.assertIs(getattr(runner, name), getattr(paths, name))

    def test_consumers_use_shared_paths(self):
        from software.cta import wh_information
        from software.station import hardware_preflight

        self.assertIs(wh_information.DEFAULT_CTA_BINARY, paths.DEFAULT_CTA_BINARY)
        self.assertIs(wh_information.DEFAULT_CTA_DIRECTORY, paths.DEFAULT_CTA_DIRECTORY)
        self.assertIs(hardware_preflight.DEFAULT_CTA_BINARY, paths.DEFAULT_CTA_BINARY)
        self.assertIs(hardware_preflight.DEFAULT_RESULTS_ROOT, paths.DEFAULT_RESULTS_ROOT)
        self.assertIs(
            hardware_preflight.DEFAULT_CANONICAL_SCHEDULE, paths.DEFAULT_CANONICAL_SCHEDULE
        )


if __name__ == "__main__":
    unittest.main()
