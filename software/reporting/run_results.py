"""List saved conformance runs and resolve their files safely for the Data page.

Every lookup goes through an allowlist built from the directory contents, so a
requested name can never reach outside this station's results directory.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from software.reporting.run_data import parse_timestamp
from software.reporting.run_files import CTA_EVENTS_CSV, ORCHESTRATOR_EVENTS_CSV, POWER_CSV, iter_csv_rows

RUN_MARKER_FILES = (ORCHESTRATOR_EVENTS_CSV, POWER_CSV, CTA_EVENTS_CSV)
DOWNLOAD_TYPES = {
    ".png": "image/png",
    ".csv": "text/csv; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _is_run(path: Path) -> bool:
    """Whether ``path`` is a directory holding at least one run log."""
    return path.is_dir() and any((path / name).is_file() for name in RUN_MARKER_FILES)


def run_directory(results_directory: Path, name: str) -> Path | None:
    """Return the run directory called ``name`` directly inside the results directory."""
    if not results_directory.is_dir():
        return None
    allowed = {path.name: path for path in results_directory.iterdir() if _is_run(path)}
    return allowed.get(name)


def run_files(directory: Path) -> list[dict[str, str]]:
    """Return downloadable files directly inside a run directory."""
    return [
        {"name": path.name, "type": path.suffix.lstrip(".")}
        for path in sorted(directory.iterdir())
        if path.is_file() and path.suffix in DOWNLOAD_TYPES
    ]


def run_file(directory: Path, name: str) -> Path | None:
    """Return the downloadable file called ``name`` in the run directory, if allowed."""
    allowed = {item["name"] for item in run_files(directory)}
    return directory / name if name in allowed else None


def summarize_run(directory: Path) -> dict[str, Any]:
    """Return list-view facts from the run's orchestrator log (cheap to read)."""
    summary: dict[str, Any] = {
        "name": directory.name, "start": None, "end": None, "outcome": None, "draws": 0,
    }
    path = directory / ORCHESTRATOR_EVENTS_CSV
    if path.is_file():
        for row in iter_csv_rows(path):
            event = (row.get("event") or "").strip()
            t = parse_timestamp(row.get("timestamp_pacific"))
            if event == "run_created" and summary["start"] is None:
                summary["start"] = t
            elif event == "test_started":
                summary["start"] = t
            elif event in {"run_finished", "run_interrupted"}:
                summary["end"] = t
                summary["outcome"] = (row.get("status") or "").strip() or event
            elif event == "water_draw_started":
                summary["draws"] += 1
    if summary["start"] is None:
        # Older runs without an orchestrator log: fall back to the folder time.
        summary["start"] = directory.stat().st_mtime
    summary["duration_seconds"] = (
        summary["end"] - summary["start"] if summary["end"] is not None else None
    )
    return summary


def list_runs(results_directory: Path, *, exclude: Path | None = None) -> list[dict[str, Any]]:
    """Return saved runs newest first, leaving out ``exclude`` (the running test)."""
    if not results_directory.is_dir():
        return []
    excluded = exclude.resolve() if exclude is not None else None
    runs = [
        summarize_run(path)
        for path in results_directory.iterdir()
        if _is_run(path) and path.resolve() != excluded
    ]
    return sorted(runs, key=lambda run: run["start"] or 0, reverse=True)
