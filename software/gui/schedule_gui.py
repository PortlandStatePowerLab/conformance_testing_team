#!/usr/bin/env python3
"""Serve a small local browser editor for canonical schedule CSV files."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import socket
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs, unquote, urlsplit

# Support both module and direct-script launches.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


from software.results_config import ACTIVE_RESULTS_YEAR, DEFAULT_RESULTS_ROOT, RESULTS_REPOSITORIES

try:
    from software.cta.cta_operational_states import EXPECTED_STATES_BY_ACTION
    from software.scheduling.schedule_parser import (
        ADVANCED_UNIT_CODES,
        CTA_ACTION_CODES,
        DRAW_EXTENDED_SCHEDULE_COLUMNS,
        MAX_DURATION,
        ScheduleEvent,
        FhrStartConflict,
        ScheduleValidationError,
        load_schedule,
    )
    from software.station.hardware_preflight import (
        PreflightCheck,
        build_parser as build_preflight_parser,
        run_preflight,
    )
    from software.cta.wh_information import read_wh_information
    from software.gui.run_data import RunData, load_run
    from software.gui.run_results import DOWNLOAD_TYPES, list_runs, run_directory as saved_run_directory, run_file, run_files
    from software.station.station_identity import station_results_directory
except ImportError:
    from software.cta.cta_operational_states import EXPECTED_STATES_BY_ACTION
    from software.scheduling.schedule_parser import (
        ADVANCED_UNIT_CODES,
        CTA_ACTION_CODES,
        DRAW_EXTENDED_SCHEDULE_COLUMNS,
        MAX_DURATION,
        ScheduleEvent,
        FhrStartConflict,
        ScheduleValidationError,
        load_schedule,
    )
    from software.station.hardware_preflight import (
        PreflightCheck,
        build_parser as build_preflight_parser,
        run_preflight,
    )
    from software.cta.wh_information import read_wh_information
    from software.gui.run_data import RunData, load_run
    from software.gui.run_results import DOWNLOAD_TYPES, list_runs, run_directory as saved_run_directory, run_file, run_files
    from software.station.station_identity import station_results_directory


GUI_DIRECTORY = Path(__file__).resolve().parent
SOFTWARE_DIRECTORY = GUI_DIRECTORY.parent
DEFAULT_SCHEDULE_DIRECTORY = GUI_DIRECTORY / "gui_schedules"
EDITOR_PATH = GUI_DIRECTORY / "templates" / "schedule_gui.html"
STATIC_DIRECTORY = GUI_DIRECTORY / "static"
PAGE_PATHS = {
    "/live": GUI_DIRECTORY / "templates" / "live.html",
    "/data": GUI_DIRECTORY / "templates" / "data.html",
}
STATIC_CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
SAFE_SCHEDULE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
STATION_HOSTNAME = re.compile(r"WH[-_]?station[-_]?(\d+)\Z", re.IGNORECASE)
MAX_REQUEST_BYTES = 1_000_000
DEFAULT_IDLE_TIMEOUT_HOURS = 168.0
DEFAULT_RUN_DIRECTORY = SOFTWARE_DIRECTORY.parent / "runtime_logs" / "gui_runs"
DEFAULT_EQUIPMENT_DIRECTORY = SOFTWARE_DIRECTORY.parent / "saved_data" / "private" / "equipment"
PACIFIC = ZoneInfo("America/Los_Angeles")
PREFLIGHT_MAX_AGE_SECONDS = 300
ACTIVE_RUN_STATES = {
    "launching", "initializing", "running", "finalizing",
    "generating_outputs", "publishing_results", "stopping",
}
STOPPABLE_RUN_STATES = {"launching", "initializing", "running"}
TERMINAL_RUN_STATES = {"completed", "completed_with_warnings", "failed", "stopped"}
EQUIPMENT_FIELDS = {
    "manufacturer": str, "model_number": str, "year": int, "voltage": str,
    "capacity_gallons": int, "station_id": str, "date_added": str,
    "equipment_id": str, "display_name": str,
}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_station_equipment(
    hostname: str, directory: Path = DEFAULT_EQUIPMENT_DIRECTORY
) -> dict[str, Any]:
    """Load descriptive equipment data selected by the actual Pi hostname."""
    station_suffix_from_hostname(hostname)
    try:
        value = _read_json(directory / f"{hostname}.json")
    except FileNotFoundError as exc:
        raise ValueError(f"equipment information not configured for {hostname}") from exc
    if not isinstance(value, dict):
        raise ValueError("equipment information must be a JSON object")
    missing = sorted(set(EQUIPMENT_FIELDS).difference(value))
    from software.station.equipment_metadata import FHR_ELEMENT_RELEASE_FIELD, fhr_release_on_element_cut_out

    # Optional fields: the setpoint, its conversion, and whether FHR draws may start at element cut-out.
    extra = sorted(set(value).difference(
        set(EQUIPMENT_FIELDS) | {"temperature_setpoint_f", "setpoint_conversion", FHR_ELEMENT_RELEASE_FIELD}
    ))
    if missing or extra:
        raise ValueError(
            f"equipment fields invalid; missing={missing}, unexpected={extra}"
        )
    for field, expected_type in EQUIPMENT_FIELDS.items():
        if not isinstance(value[field], expected_type) or isinstance(value[field], bool):
            expected_name = "number" if isinstance(expected_type, tuple) else expected_type.__name__
            raise ValueError(f"equipment field {field} must be {expected_name}")
    if value["station_id"] != hostname:
        raise ValueError(
            f"equipment station_id {value['station_id']!r} does not match "
            f"Pi hostname {hostname!r}"
        )
    if value["year"] < 1900 or value["capacity_gallons"] <= 0:
        raise ValueError("equipment year and capacity must be positive")
    if "temperature_setpoint_f" in value and (
        isinstance(value["temperature_setpoint_f"], bool)
        or not isinstance(value["temperature_setpoint_f"], (int, float))
        or not math.isfinite(float(value["temperature_setpoint_f"]))
    ):
        raise ValueError("equipment temperature_setpoint_f must be finite")
    fhr_release_on_element_cut_out(value)  # raises unless absent, true, or false
    from software.station.equipment_metadata import generate_public_equipment

    public_directory = (
        directory.parent.parent / "equipment"
        if directory.parent.name == "private"
        else directory.parent / "public_equipment"
    )
    generate_public_equipment(directory / f"{hostname}.json", public_directory)
    return value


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
    results_root: Path = DEFAULT_RESULTS_ROOT,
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


def station_suffix_from_hostname(hostname: str) -> str:
    """Return the filename suffix for a recognized water-heater station."""
    match = STATION_HOSTNAME.fullmatch(hostname.strip())
    if match is None:
        raise ValueError(
            f"hostname {hostname!r} is not a recognized WH-station<number> name"
        )
    return f"WH_{int(match.group(1))}"


def shared_schedule_filename(name: str) -> str:
    """Build a station-independent stored filename from a friendly name."""
    return normalize_schedule_name(name)


def friendly_schedule_name(filename: str) -> str:
    """Return the browser-visible name of a shared schedule."""
    return Path(normalize_schedule_name(filename)).stem


def shared_schedule_choices(directory: Path) -> list[dict[str, str]]:
    """List schedules shared by every water-heater station."""
    if not directory.is_dir():
        return []
    choices = []
    for path in directory.glob("*.csv"):
        choices.append(
            {
                "filename": path.name,
                "name": friendly_schedule_name(path.name),
            }
        )
    return sorted(choices, key=lambda item: item["name"].lower())


def editor_metadata(hostname: str | None = None) -> dict[str, Any]:
    """Describe editor choices from the same definitions used by Python."""
    actions = []
    for action in CTA_ACTION_CODES:
        actions.append(
            {
                "action": action,
                "event_type": "cta",
                "expected_operational_states": list(
                    EXPECTED_STATES_BY_ACTION.get(action, ())
                ),
                "fields": (
                    [
                        "event_duration_minutes",
                        "advanced_value",
                        "advanced_units",
                        "advanced_efficiency",
                    ]
                    if action == "advanced_load_up"
                    else [] if action == "outside_communication" else ["event_duration_minutes"]
                ),
            }
        )
    actions.extend(
        [
            {
                "action": "water_draw",
                "event_type": "water_draw",
                "expected_operational_states": [],
                "fields": [
                    "draw_type", "target_volume_gal", "expected_flow_gpm",
                    "temp_drop_f", "max_draw_minutes",
                ],
            },
            {
                "action": "end",
                "event_type": "test",
                "expected_operational_states": [],
                "fields": [],
            },
        ]
    )
    resolved_hostname = hostname or socket.gethostname()
    station_match = STATION_HOSTNAME.fullmatch(resolved_hostname.strip())
    equipment = None
    equipment_error = None
    if station_match:
        try:
            equipment = load_station_equipment(resolved_hostname)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            equipment_error = str(exc)
    return {
        "hostname": resolved_hostname,
        "station_suffix": (
            station_suffix_from_hostname(resolved_hostname) if station_match else ""
        ),
        "equipment": equipment,
        "equipment_error": equipment_error,
        "actions": actions,
        "advanced_units": list(ADVANCED_UNIT_CODES),
        "advanced_efficiencies": [
            {"value": 0, "label": "0 — Off"},
            {"value": 1, "label": "1 — Least energy efficient"},
            *(
                {"value": value, "label": str(value)}
                for value in range(2, 9)
            ),
            {"value": 9, "label": "9 — Most energy efficient"},
            {"value": 10, "label": "10 — Vacation mode (optional SGD support)"},
        ],
    }


def normalize_schedule_name(value: str) -> str:
    """Return a safe CSV filename without allowing directory traversal."""
    name = value.strip()
    if name.lower().endswith(".csv"):
        name = name[:-4]
    if not SAFE_SCHEDULE_NAME.fullmatch(name):
        raise ValueError(
            "schedule name must be 1-80 letters, numbers, underscores, or hyphens"
        )
    return f"{name}.csv"


GUI_SCHEDULE_COLUMNS = DRAW_EXTENDED_SCHEDULE_COLUMNS + ("automatic_outside_communication", "fhr_enabled", "fhr_grid_emergency")


def _canonical_rows(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise ValueError("schedule must contain at least one row")
    rows: list[dict[str, str]] = []
    for index, source in enumerate(value, start=1):
        if not isinstance(source, dict):
            raise ValueError(f"row {index} must be an object")
        unexpected = sorted(set(source).difference(GUI_SCHEDULE_COLUMNS))
        if unexpected:
            raise ValueError(f"row {index} contains unknown fields: {unexpected}")
        rows.append(
            {
                column: "" if source.get(column) is None else str(source.get(column, ""))
                for column in GUI_SCHEDULE_COLUMNS
            }
        )
    return rows


def derive_rows(value: Any) -> list[dict[str, str]]:
    """Derive technical canonical fields from each user-selected action."""
    rows = _canonical_rows(value)
    action_counts: Counter[str] = Counter()
    metadata = {item["action"]: item for item in editor_metadata()["actions"]}
    for row in rows:
        action = row["action"].strip().lower()
        details = metadata.get(action)
        if details is None:
            continue
        action_counts[action] += 1
        row["action"] = action
        row["event_type"] = details["event_type"]
        row["event_id"] = (
            "test_end" if action == "end" else f"{action}_{action_counts[action]}"
        )
        row["expected_operational_states"] = "|".join(
            str(state) for state in details["expected_operational_states"]
        )
        if row["event_duration_minutes"].strip().lower() == MAX_DURATION:
            row["event_duration_minutes"] = MAX_DURATION
    return rows


def _write_rows(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=GUI_SCHEDULE_COLUMNS, lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(rows)


def _schedule_summary(events: list[ScheduleEvent]) -> dict[str, Any]:
    test_end = next(event for event in events if event.event_type == "test")
    return {
        "automatic_outside_communication": all(event.automatic_outside_communication for event in events),
        "enabled_events": len(events),
        "cta_events": sum(event.event_type == "cta" for event in events),
        "water_draws": sum(event.event_type == "water_draw" for event in events),
        "duration_seconds": test_end.offset_seconds,
        "dependent_end": test_end.dependent_end,
        "duration_estimated": test_end.dependent_end,
    }


def validate_rows(value: Any) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Validate browser rows through the existing authoritative CSV parser."""
    rows = derive_rows(value)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", suffix=".csv", delete=False
        ) as handle:
            temporary_path = Path(handle.name)
            writer = csv.DictWriter(
                handle, fieldnames=GUI_SCHEDULE_COLUMNS, lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
        events = load_schedule(temporary_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return rows, _schedule_summary(events)


def save_schedule(
    directory: Path, name: str, value: Any
) -> tuple[Path, dict[str, Any]]:
    """Validate and atomically save one canonical GUI-authored schedule."""
    filename = normalize_schedule_name(name)
    rows, summary = validate_rows(value)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / filename
    if destination.is_file():
        try:
            existing_rows, _ = validate_rows(load_schedule_rows(destination))
        except FhrStartConflict:
            existing_rows = None  # Allow replacing the old conflict with validated rows.
        if existing_rows == rows:
            return destination, summary
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="",
            dir=directory,
            prefix=f".{filename}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
        _write_rows(temporary_path, rows)
        load_schedule(temporary_path)
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return destination, summary


def load_schedule_rows(path: Path) -> list[dict[str, str]]:
    try:
        load_schedule(path)
    except FhrStartConflict:
        pass  # The editor must be able to display the conflicting rows.
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def schedule_uses_water(path: Path) -> bool:
    """Return whether an already-saved schedule requires water preflight."""
    return any(event.event_type == "water_draw" for event in load_schedule(path))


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


class ScheduleGuiHandler(BaseHTTPRequestHandler):
    schedule_directory = DEFAULT_SCHEDULE_DIRECTORY
    editor_path = EDITOR_PATH
    hostname = socket.gethostname()
    station_suffix = ""
    preflight_lock = threading.Lock()
    wh_information_lock = threading.Lock()
    run_lock = threading.Lock()
    run_directory = DEFAULT_RUN_DIRECTORY
    preflight_receipts: dict[str, float] = {}
    live_cache = LiveRunCache()
    results_root = DEFAULT_RESULTS_ROOT

    def _record_http_activity(self) -> None:
        self.server.last_http_activity = time.monotonic()

    def _json(self, status: HTTPStatus, payload: Any) -> None:
        self._send_bytes(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_results(self, path: str, query: str) -> None:
        requested = parse_qs(query, keep_blank_values=True).get("year", [str(ACTIVE_RESULTS_YEAR)])
        years = {str(year): year for year in RESULTS_REPOSITORIES}
        if len(requested) != 1 or requested[0] not in years:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Unknown results year"})
            return
        year = years[requested[0]]
        root = self.results_root
        if year != ACTIVE_RESULTS_YEAR:
            root = root.parent / RESULTS_REPOSITORIES[year]
        results = station_results_directory(root, self.hostname)
        if path == "/api/results":
            run = current_run(self.run_directory)
            active = run.get("result_directory") if run and run.get("state") in ACTIVE_RUN_STATES else None
            self._json(HTTPStatus.OK, {
                "station_directory": results.name,
                "year": year,
                "active_year": ACTIVE_RESULTS_YEAR,
                "years": sorted(RESULTS_REPOSITORIES, reverse=True),
                "available": root.is_dir(),
                "runs": list_runs(results, exclude=Path(active) if active else None),
            })
            return
        parts = [unquote(part) for part in path[len("/api/results/"):].split("/")]
        directory = saved_run_directory(results, parts[0]) if parts and parts[0] else None
        if directory is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "run not found"})
            return
        if parts[1:] == ["data"]:
            data = load_run(directory)
            appended, _ = data.points_since(None)
            self._json(HTTPStatus.OK, {
                "name": directory.name,
                "appended": appended,
                "stats": data.statistics(),
                "files": run_files(directory),
            })
            return
        if len(parts) == 3 and parts[1] == "files":
            target = run_file(directory, parts[2])
            if target is not None:
                self._send_bytes(HTTPStatus.OK, target.read_bytes(), DOWNLOAD_TYPES[target.suffix])
                return
        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _send_live(self, query: str) -> None:
        run = current_run(self.run_directory)
        if not run or run.get("state") not in ACTIVE_RUN_STATES:
            self._json(HTTPStatus.CONFLICT, {"error": "no test is running", "run": run})
            return
        configured = run.get("result_directory")
        if not configured or not Path(configured).is_dir():
            # Launching: the runner has not created its result directory yet.
            self._json(HTTPStatus.OK, {"run": run, "cursor": {}, "appended": {}, "stats": None})
            return
        try:
            payload = self.live_cache.snapshot(Path(configured), parse_live_cursor(query))
        except OSError as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"run data could not be read: {exc}", "run": run})
            return
        progress = current_run_progress(self.run_directory, run)
        self._json(HTTPStatus.OK, {"run": run, "progress": progress, **payload})

    def _send_static(self, name: str) -> None:
        """Serve one vendored file directly inside STATIC_DIRECTORY by exact name."""
        allowed = {
            path.name: path for path in STATIC_DIRECTORY.iterdir()
            if path.is_file() and path.suffix in STATIC_CONTENT_TYPES
        } if STATIC_DIRECTORY.is_dir() else {}
        path = allowed.get(name)
        if path is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        self._send_bytes(HTTPStatus.OK, path.read_bytes(), STATIC_CONTENT_TYPES[path.suffix])

    def _request_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if not 0 < length <= MAX_REQUEST_BYTES:
            raise ValueError("request body is empty or too large")
        try:
            value = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("request body must be valid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    def _stream_preflight(self, filename: str) -> None:
        if run_is_active(self.run_directory):
            self._json(
                HTTPStatus.CONFLICT,
                {"error": "hardware preflight is unavailable while a test is active"},
            )
            return
        if self.wh_information_lock.locked():
            self._json(
                HTTPStatus.CONFLICT,
                {"error": "hardware preflight cannot run during Get WH Info"},
            )
            return
        friendly_schedule_name(filename)
        path = self.schedule_directory / normalize_schedule_name(filename)
        if not path.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"error": "schedule not found"})
            return
        if not self.preflight_lock.acquire(blocking=False):
            self._json(
                HTTPStatus.CONFLICT,
                {"error": "another hardware preflight is already running"},
            )
            return
        try:
            water = schedule_uses_water(path)
            arguments = ["--schedule", str(path)]
            if water:
                arguments.insert(0, "--water")
            preflight_args = build_preflight_parser().parse_args(arguments)

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            def send(payload: dict[str, Any]) -> None:
                self.wfile.write((json.dumps(payload) + "\n").encode("utf-8"))
                self.wfile.flush()

            try:
                send({"type": "start", "schedule": filename, "water": water})

                def report(check: PreflightCheck) -> None:
                    status = "PASS" if check.passed else "FAIL"
                    print(f"PREFLIGHT_{status} {check.name}: {check.details}")
                    send(
                        {
                            "type": "check",
                            "name": check.name,
                            "passed": check.passed,
                            "details": check.details,
                        }
                    )

                checks = run_preflight(preflight_args, on_check=report)
                failures = sum(not check.passed for check in checks)
                print(
                    f"PREFLIGHT_SUMMARY passed={len(checks) - failures} "
                    f"failed={failures} water={str(water).lower()}"
                )
                send(
                    {
                        "type": "summary",
                        "passed": len(checks) - failures,
                        "failed": failures,
                        "water": water,
                    }
                )
                if failures == 0:
                    self.preflight_receipts[filename] = time.monotonic()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        finally:
            self.preflight_lock.release()

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        # Polling from the Live and Data pages deliberately does not keep an idle GUI alive.
        if url.path == "/api/live":
            self._send_live(url.query)
            return
        if url.path == "/api/live/status":
            run = current_run(self.run_directory)
            active = bool(run and run.get("state") in ACTIVE_RUN_STATES)
            self._json(HTTPStatus.OK, {"active": active, "run": run})
            return
        self._record_http_activity()
        if url.path in PAGE_PATHS:
            self._send_bytes(HTTPStatus.OK, PAGE_PATHS[url.path].read_bytes(), "text/html; charset=utf-8")
            return
        if url.path == "/api/results" or url.path.startswith("/api/results/"):
            self._send_results(url.path, url.query)
            return
        if self.path == "/":
            body = self.editor_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/static/"):
            self._send_static(unquote(self.path[len("/static/"):]))
            return
        if self.path == "/api/schedules":
            self._json(
                HTTPStatus.OK,
                {
                    "schedules": shared_schedule_choices(self.schedule_directory)
                },
            )
            return
        if self.path == "/api/metadata":
            self._json(HTTPStatus.OK, editor_metadata(self.hostname))
            return
        if self.path == "/api/runs/current":
            self._json(HTTPStatus.OK, {"run": current_run(self.run_directory)})
            return
        prefix = "/api/schedules/"
        if self.path.startswith(prefix):
            try:
                requested = unquote(self.path[len(prefix) :])
                friendly_schedule_name(requested)
                filename = normalize_schedule_name(requested)
                path = self.schedule_directory / filename
                rows = load_schedule_rows(path)
                try:
                    _, summary = validate_rows(rows)
                except FhrStartConflict as exc:
                    self._json(HTTPStatus.OK, {"name": filename, "display_name": friendly_schedule_name(filename),
                                               "rows": rows, "errors": exc.errors})
                    return
                self._json(
                    HTTPStatus.OK,
                    {
                        "name": filename,
                        "display_name": friendly_schedule_name(filename),
                        "rows": rows,
                        "summary": summary,
                    },
                )
            except FileNotFoundError:
                self._json(HTTPStatus.NOT_FOUND, {"error": "schedule not found"})
            except (OSError, ValueError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        self._record_http_activity()
        try:
            request = self._request_json()
            if self.path == "/api/validate":
                _, summary = validate_rows(request.get("rows"))
                self._json(HTTPStatus.OK, {"valid": True, "summary": summary})
                return
            if self.path == "/api/save":
                destination, summary = save_schedule(
                    self.schedule_directory,
                    shared_schedule_filename(str(request.get("name", ""))),
                    request.get("rows"),
                )
                self._json(
                    HTTPStatus.OK,
                    {"saved": destination.name, "summary": summary},
                )
                self.preflight_receipts.pop(destination.name, None)
                return
            if self.path == "/api/preflight":
                self._stream_preflight(str(request.get("filename", "")))
                return
            if self.path == "/api/runs":
                filename = str(request.get("filename", ""))
                friendly_schedule_name(filename)
                path = self.schedule_directory / normalize_schedule_name(filename)
                receipt = self.preflight_receipts.get(filename)
                if receipt is None or time.monotonic() - receipt > PREFLIGHT_MAX_AGE_SECONDS:
                    raise RuntimeError("preflight must pass within five minutes before starting")
                if self.preflight_lock.locked() or self.wh_information_lock.locked():
                    raise RuntimeError("another hardware operation is still running")
                with self.run_lock:
                    result = launch_run(
                        self.run_directory, path, water=schedule_uses_water(path)
                    )
                self.preflight_receipts.pop(filename, None)
                self._json(HTTPStatus.ACCEPTED, {"run": result})
                return
            if self.path == "/api/runs/current/dismiss":
                with self.run_lock:
                    dismiss_current_run(self.run_directory)
                self._json(HTTPStatus.OK, {"dismissed": True})
                return
            if self.path == "/api/runs/current/stop":
                with self.run_lock:
                    result = request_current_run_stop(self.run_directory)
                self._json(HTTPStatus.ACCEPTED, {"run": result})
                return
            if self.path == "/api/runs/current/delete-results":
                with self.run_lock:
                    result = delete_current_stopped_results(self.run_directory)
                self._json(HTTPStatus.OK, {"run": result})
                return
            if self.path == "/api/wh-information":
                if run_is_active(self.run_directory):
                    self._json(
                        HTTPStatus.CONFLICT,
                        {"error": "Get WH Info is unavailable while a test is active"},
                    )
                    return
                if self.preflight_lock.locked():
                    self._json(
                        HTTPStatus.CONFLICT,
                        {"error": "Get WH Info cannot run during hardware preflight"},
                    )
                    return
                if not self.wh_information_lock.acquire(blocking=False):
                    self._json(
                        HTTPStatus.CONFLICT,
                        {"error": "a water-heater information request is already running"},
                    )
                    return
                try:
                    self._json(HTTPStatus.OK, read_wh_information())
                finally:
                    self.wh_information_lock.release()
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except ScheduleValidationError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"errors": list(exc.errors)})
        except (OSError, RuntimeError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def log_message(self, format: str, *args: Any) -> None:
        print(f"SCHEDULE_GUI {self.address_string()} {format % args}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument(
        "--idle-timeout-hours",
        type=positive_hours,
        default=DEFAULT_IDLE_TIMEOUT_HOURS,
        help="exit after this many hours without a GET or POST request",
    )
    parser.add_argument("--run-directory", type=Path, default=DEFAULT_RUN_DIRECTORY)
    parser.add_argument(
        "--schedule-directory", type=Path, default=DEFAULT_SCHEDULE_DIRECTORY
    )
    return parser


def positive_hours(value: str) -> float:
    """Parse a positive hour count, including decimal values."""
    try:
        hours = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number of hours") from exc
    if not hours > 0 or hours == float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return hours


def serve_until_idle(
    server: ThreadingHTTPServer,
    idle_timeout_seconds: float,
    *,
    monotonic=time.monotonic,
) -> bool:
    """Handle requests until inactivity expires; return True on idle timeout."""
    server.last_http_activity = monotonic()
    while True:
        remaining = idle_timeout_seconds - (
            monotonic() - server.last_http_activity
        )
        if remaining <= 0:
            return True
        server.timeout = min(1.0, remaining)
        server.handle_request()


def main() -> int:
    args = build_parser().parse_args()
    hostname = socket.gethostname()
    station_suffix = station_suffix_from_hostname(hostname)
    handler = type(
        "ConfiguredScheduleGuiHandler",
        (ScheduleGuiHandler,),
        {
            "schedule_directory": args.schedule_directory,
            "hostname": hostname,
            "station_suffix": station_suffix,
            "run_directory": args.run_directory,
        },
    )
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"SCHEDULE_GUI_READY http://{args.host}:{args.port}")
    timed_out = False
    try:
        timed_out = serve_until_idle(
            server, args.idle_timeout_hours * 60 * 60
        )
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    if timed_out:
        print(
            "SCHEDULE_GUI_IDLE_TIMEOUT No GET or POST requests for "
            f"{args.idle_timeout_hours:g} hours"
        )
    print("SCHEDULE_GUI_STOPPED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
