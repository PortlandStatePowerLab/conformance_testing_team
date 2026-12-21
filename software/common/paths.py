"""Repository and station path defaults shared by the runner and its tools.

``ROOT_DIRECTORY`` is the directory that holds this repository and the
sibling ``cta_2045_controller`` checkout on each station Pi.
"""

from pathlib import Path

SOFTWARE_DIRECTORY = Path(__file__).resolve().parents[1]
CONFORMANCE_REPOSITORY = SOFTWARE_DIRECTORY.parent
ROOT_DIRECTORY = CONFORMANCE_REPOSITORY.parent
DEFAULT_MASTER_SCHEDULE = SOFTWARE_DIRECTORY / "schedules" / "conformance_test_schedule_main.xlsx"
DEFAULT_CANONICAL_SCHEDULE = SOFTWARE_DIRECTORY / "schedules" / "conformance_test_schedule.csv"
DEFAULT_RESULTS_ROOT = CONFORMANCE_REPOSITORY / "saved_data" / "conformance_runs"
DEFAULT_EQUIPMENT_DIRECTORY = CONFORMANCE_REPOSITORY / "saved_data" / "private" / "equipment"
DEFAULT_CALIBRATION_DIRECTORY = CONFORMANCE_REPOSITORY / "saved_data" / "calibration"
DEFAULT_CTA_DIRECTORY = ROOT_DIRECTORY / "cta_2045_controller" / "dcs" / "controller"
DEFAULT_CTA_BINARY = (
    ROOT_DIRECTORY
    / "cta_2045_controller"
    / "dcs"
    / "build"
    / "debug"
    / "cta2045_controller"
)
DEFAULT_CTA_SCHEDULE = DEFAULT_CTA_DIRECTORY / "schedule.csv"
