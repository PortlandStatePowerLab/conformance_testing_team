#!/usr/bin/env python3
"""Serve a small local browser editor for canonical schedule CSV files."""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root


from software.scheduling.schedule_parser import ScheduleValidationError
from software.station.hardware_preflight import (
    PreflightCheck,
    build_parser as build_preflight_parser,
    run_preflight,
)
from software.cta.wh_information import read_wh_information
from software.gui.run_control import (
    ACTIVE_RUN_STATES,
    LiveRunCache,
    current_run,
    current_run_progress,
    delete_current_stopped_results,
    dismiss_current_run,
    launch_run,
    parse_live_cursor,
    request_current_run_stop,
    run_is_active,
)
from software.reporting.run_data import load_run
from software.reporting.run_results import DOWNLOAD_TYPES, list_runs, run_directory as saved_run_directory, run_file, run_files
from software.gui.schedule_files import (
    friendly_schedule_name,
    load_schedule_rows,
    normalize_schedule_name,
    save_schedule,
    schedule_uses_water,
    shared_schedule_choices,
    shared_schedule_filename,
    validate_rows,
)
from software.gui.station_info import editor_metadata, station_suffix_from_hostname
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
MAX_REQUEST_BYTES = 1_000_000
DEFAULT_IDLE_TIMEOUT_HOURS = 168.0
DEFAULT_RUN_DIRECTORY = SOFTWARE_DIRECTORY.parent / "runtime_logs" / "gui_runs"
PREFLIGHT_MAX_AGE_SECONDS = 300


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
    results_root = SOFTWARE_DIRECTORY.parent / "saved_data" / "conformance_runs"

    def _results_directory(self) -> Path:
        """This station's saved results, as the runner names them (WH-<n>)."""
        return station_results_directory(self.results_root, self.hostname)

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

    def _send_results(self, path: str) -> None:
        results = self._results_directory()
        if path == "/api/results":
            run = current_run(self.run_directory)
            active = run.get("result_directory") if run and run.get("state") in ACTIVE_RUN_STATES else None
            self._json(HTTPStatus.OK, {
                "station_directory": results.name,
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
            self._send_results(url.path)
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
                _, summary = validate_rows(rows)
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
