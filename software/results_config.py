"""Shared station results locations. Only the active year receives new runs."""
from pathlib import Path

ACTIVE_RESULTS_YEAR = 2027
RESULTS_REPOSITORIES = {
    2026: "conformance_runs",
    2027: "conformance_runs_2027",
}
DEFAULT_RESULTS_ROOT = (
    Path(__file__).resolve().parents[1] / "saved_data" / RESULTS_REPOSITORIES[ACTIVE_RESULTS_YEAR]
)
ACTIVE_REMOTE = f"PortlandStatePowerLab/jeff_conformance_test_saved_data_{ACTIVE_RESULTS_YEAR}"
