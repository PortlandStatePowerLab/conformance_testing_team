"""Start, track, stop, and dismiss the GUI's detached conformance runs.

Run state lives in files under the GUI run directory: current.json points at
the active run and each run folder holds status.json, which the detached
gui_run_worker keeps updated.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from software.common.paths import SOFTWARE_DIRECTORY
from software.reporting.run_data import RunData
from software.scheduling.schedule_parser import load_schedule


PACIFIC = ZoneInfo("America/Los_Angeles")


ACTIVE_RUN_STATES = {
    "launching", "initializing", "running", "finalizing",
    "generating_outputs", "publishing_results", "stopping",
}


STOPPABLE_RUN_STATES = {"launching", "initializing", "running"}


TERMINAL_RUN_STATES = {"completed", "failed", "stopped"}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def current_run(run_directory: Path) -> dict[str, Any] | None:
    pointer = run_directory / "current.json"
    if not pointer.is_file():
        return None
    try:
        current = _read_json(pointer)
        if current.get("dismissed") is True:
            return None
        run_id = str(current["run_id"])
        status = _read_json(run_directory / run_id / "status.json")
        heartbeat = status.get("last_heartbeat_at")
        if heartbeat and status.get("state") in {
            "launching", "initializing", "running", "stopping", "finalizing",
            "generating_outputs", "publishing_results",
        }:
            age = (datetime.now(PACIFIC) - datetime.fromisoformat(heartbeat)).total_seconds()
            status["status_age_seconds"] = max(0, int(age))
            status["stale"] = age > 90
        return status
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        return {"state": "unknown", "error": "run status could not be read"}


def current_run_progress(run_directory: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """Return the runner's latest schedule progress for the current run, if any."""
    run_id = run.get("run_id")
    if not run_id:
        return None
    try:
        return _read_json(run_directory / str(run_id) / "runner_progress.json")
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def run_is_active(run_directory: Path) -> bool:
    run = current_run(run_directory)
    return bool(run and run.get("state") in ACTIVE_RUN_STATES)


def dismiss_current_run(run_directory: Path) -> None:
    """Hide a terminal run from the operator dashboard without deleting it."""
    pointer = run_directory / "current.json"
    if not pointer.is_file():
        return
    current = _read_json(pointer)
    run_id = str(current["run_id"])
    status = _read_json(run_directory / run_id / "status.json")
    if status.get("state") not in TERMINAL_RUN_STATES:
        raise RuntimeError("an active test cannot be dismissed")
    _atomic_json(pointer, {"run_id": run_id, "dismissed": True})


def request_current_run_stop(run_directory: Path) -> dict[str, Any]:
    """Ask the detached worker to interrupt its runner through normal cleanup."""
    pointer = _read_json(run_directory / "current.json")
    run_id = str(pointer["run_id"])
    directory = (run_directory / run_id).resolve()
    status_path = directory / "status.json"
    status = _read_json(status_path)
    if status.get("state") == "stopping":
        return status
    if status.get("state") not in STOPPABLE_RUN_STATES:
        raise RuntimeError("this test is no longer in a stoppable state")
    requested_at = datetime.now(PACIFIC).isoformat()
    _atomic_json(
        directory / "stop_requested.json",
        {"requested_at": requested_at, "run_id": run_id},
    )
    status.update(
        state="stopping",
        message="Stop requested; safely shutting down hardware.",
        stop_requested_at=requested_at,
    )
    _atomic_json(status_path, status)
    return status


def delete_current_stopped_results(
    run_directory: Path,
    *,
    results_root: Path = SOFTWARE_DIRECTORY.parent / "saved_data" / "conformance_runs",
) -> dict[str, Any]:
    """Delete only the saved result directory for a safely stopped GUI run."""
    pointer = _read_json(run_directory / "current.json")
    run_id = str(pointer["run_id"])
    status_path = run_directory / run_id / "status.json"
    status = _read_json(status_path)
    if status.get("state") != "stopped":
        raise RuntimeError("results can be deleted only after a test is safely stopped")
    configured = status.get("result_directory")
    if not configured:
        raise RuntimeError("the stopped run has no recorded result directory")
    target = Path(str(configured)).resolve()
    root = results_root.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("stopped result directory is outside the results root") from exc
    if target == root:
        raise RuntimeError("refusing to delete the results root")
    if target.exists():
        shutil.rmtree(target)
    status.update(
        results_deleted=True,
        results_deleted_at=datetime.now(PACIFIC).isoformat(),
        message="Stopped test results were deleted by the operator.",
    )
    _atomic_json(status_path, status)
    return status


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".run.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def launch_run(run_directory: Path, schedule: Path, *, water: bool) -> dict[str, Any]:
    active = current_run(run_directory)
    if active and active.get("state") in ACTIVE_RUN_STATES:
        raise RuntimeError("a conformance test is already active on this station")
    now = datetime.now(PACIFIC)
    run_id = f"gui_{now.strftime('%Y_%m_%d_%H%M%S_%f_%Z')}"
    directory = run_directory / run_id
    directory.mkdir(parents=True, exist_ok=False)
    snapshot = directory / "schedule.csv"
    shutil.copy2(schedule, snapshot)
    result_name = schedule.stem
    events = load_schedule(snapshot)
    test_end = next(event for event in events if event.event_type == "test")
    duration = test_end.offset_seconds
    status = {
        "run_id": run_id, "state": "launching", "schedule": schedule.name,
        "result_name": result_name,
        "schedule_snapshot": str(snapshot), "water_output_enabled": water,
        "automatic_outside_communication": all(event.automatic_outside_communication for event in events),
        "requested_at": now.isoformat(), "duration_seconds": duration,
        "dependent_end": test_end.dependent_end,
        "duration_estimated": test_end.dependent_end,
        "last_heartbeat_at": now.isoformat(),
    }
    _atomic_json(directory / "status.json", status)
    _atomic_json(run_directory / "current.json", {"run_id": run_id})
    command = [sys.executable, "-m", "software.gui.gui_run_worker",
               "--run-directory", str(directory), "--schedule", str(snapshot),
               "--repository-root", str(SOFTWARE_DIRECTORY.parent),
               "--result-name", result_name]
    if water:
        command.append("--water")
    worker_log = (directory / "worker.log").open("a", encoding="utf-8")
    try:
        subprocess.Popen(command, cwd=SOFTWARE_DIRECTORY.parent, stdin=subprocess.DEVNULL,
                         stdout=worker_log, stderr=subprocess.STDOUT,
                         start_new_session=True, close_fds=True)
    except Exception as exc:
        status.update(state="failed", error=f"worker launch failed: {exc}",
                      finished_at=datetime.now(PACIFIC).isoformat())
        _atomic_json(directory / "status.json", status)
        raise
    finally:
        worker_log.close()
    return status


def parse_live_cursor(query: str) -> dict[str, int] | None:
    """Return the browser's per-series point counts, or None to resend everything."""
    values = parse_qs(query).get("cursor")
    if not values:
        return None
    try:
        cursor = json.loads(values[0])
    except json.JSONDecodeError:
        return None
    if not isinstance(cursor, dict):
        return None
    return {
        str(name): count for name, count in cursor.items()
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0
    }


class LiveRunCache:
    """Share one incrementally updated RunData per active run directory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[Path, RunData] = {}

    def snapshot(self, directory: Path, cursor: dict[str, int] | None) -> dict[str, Any]:
        with self._lock:
            data = self._runs.get(directory)
            if data is None:
                # Only the active run is cached; forget finished ones.
                self._runs = {directory: RunData(directory)}
                data = self._runs[directory]
            data.update()
            appended, new_cursor = data.points_since(cursor)
            return {
                "cursor": new_cursor,
                "appended": appended,
                "stats": data.statistics(now=time.time()),
            }
