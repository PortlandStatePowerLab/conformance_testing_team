#!/usr/bin/env python3
"""Serve a small local browser editor for canonical schedule CSV files.

This module owns HTTP routing only: schedule files, run control, station
metadata and hardware actions are delegated to their own modules. ``--preview``
serves the editor on a laptop without touching station hardware or files.
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import SplitResult, unquote, urlsplit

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
HTML_CONTENT_TYPE = "text/html; charset=utf-8"
STATIC_CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
MAX_REQUEST_BYTES = 1_000_000
DEFAULT_IDLE_TIMEOUT_HOURS = 168.0
DEFAULT_RUN_DIRECTORY = SOFTWARE_DIRECTORY.parent / "runtime_logs" / "gui_runs"
PREFLIGHT_MAX_AGE_SECONDS = 300

PREVIEW_DIRECTORY = SOFTWARE_DIRECTORY.parent / "runtime_logs" / "gui_preview"
PREVIEW_RUN_DIRECTORY = PREVIEW_DIRECTORY / "runs"
PREVIEW_SCHEDULE_DIRECTORY = PREVIEW_DIRECTORY / "schedules"
PREVIEW_HOSTNAME = "WH-station1"
PREVIEW_DISABLED_ERROR = "Disabled in preview mode: this needs a station"
PREVIEW_BANNER = (
    b'<div id="preview-banner" role="status" style="background:#fff3cd;color:#664d03;'
    b'border:1px solid #ffda6a;padding:.6rem 1rem;text-align:center;font-weight:600;">'
    b"Preview mode \xe2\x80\x94 not connected to a station</div>"
)


@dataclass(frozen=True)
class Route:
    """One HTTP route: ``path`` is exact unless ``prefix`` is set.

    ``raw_path`` routes match the request path including any query string
    (historical behavior); others match only the path part. ``track_activity``
    False keeps background polling from resetting the idle timer.
    """

    path: str
    handler: str
    prefix: bool = False
    raw_path: bool = True
    track_activity: bool = True

    def match(self, url: SplitResult, raw: str) -> str | None:
        """Return the text after the route path when it matches, else None."""
        target = raw if self.raw_path else url.path
        if self.prefix:
            return target[len(self.path):] if target.startswith(self.path) else None
        return "" if target == self.path else None


GET_ROUTES = (
    Route("/api/live", "_get_live", raw_path=False, track_activity=False),
    Route("/api/live/status", "_get_live_status", raw_path=False, track_activity=False),
    *(Route(path, "_get_page", raw_path=False) for path in PAGE_PATHS),
    Route("/api/results", "_get_results", raw_path=False),
    Route("/api/results/", "_get_results", prefix=True, raw_path=False),
    Route("/", "_get_editor"),
    Route("/static/", "_get_static", prefix=True),
    Route("/api/schedules", "_get_schedule_list"),
    Route("/api/metadata", "_get_metadata"),
    Route("/api/runs/current", "_get_current_run"),
    Route("/api/schedules/", "_get_schedule", prefix=True),
)
POST_ROUTES = (
    Route("/api/validate", "_post_validate"),
    Route("/api/save", "_post_save"),
    Route("/api/preflight", "_post_preflight"),
    Route("/api/runs", "_post_start_run"),
    Route("/api/runs/current/dismiss", "_post_dismiss_run"),
    Route("/api/runs/current/stop", "_post_stop_run"),
    Route("/api/runs/current/delete-results", "_post_delete_results"),
    Route("/api/wh-information", "_post_wh_information"),
)


class ScheduleGuiHandler(BaseHTTPRequestHandler):
    """Route editor, Live and Data page requests.

    Configuration is set as class attributes on a per-server subclass (see
    ``main``), which is also how the tests configure it.
    """

    schedule_directory = DEFAULT_SCHEDULE_DIRECTORY
    editor_path = EDITOR_PATH
    hostname = socket.gethostname()
    station_suffix = ""
    preview_mode = False
    preflight_lock = threading.Lock()
    wh_information_lock = threading.Lock()
    run_lock = threading.Lock()
    run_directory = DEFAULT_RUN_DIRECTORY
    preflight_receipts: dict[str, float] = {}
    live_cache = LiveRunCache()
    results_root = SOFTWARE_DIRECTORY.parent / "saved_data" / "conformance_runs"

    # ----- response helpers -------------------------------------------------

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

    def _send_html(self, path: Path) -> None:
        """Serve an HTML page, adding the preview banner in preview mode."""
        body = path.read_bytes()
        if self.preview_mode:
            body = body.replace(b"<body>", b"<body>\n" + PREVIEW_BANNER, 1)
        self._send_bytes(HTTPStatus.OK, body, HTML_CONTENT_TYPE)

    def _schedule_path(self, filename: str) -> Path:
        """Validate a browser-supplied schedule name and return its path."""
        friendly_schedule_name(filename)
        return self.schedule_directory / normalize_schedule_name(filename)

    def _hardware_disabled(self) -> bool:
        """In preview mode, reply with an error and return True."""
        if self.preview_mode:
            self._json(HTTPStatus.FORBIDDEN, {"error": PREVIEW_DISABLED_ERROR})
        return self.preview_mode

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

    def _dispatch(self, routes: tuple[Route, ...], *args: Any) -> bool:
        """Call the first matching route's handler; return False if none matched."""
        url = urlsplit(self.path)
        for route in routes:
            rest = route.match(url, self.path)
            if rest is None:
                continue
            if route.track_activity:
                self._record_http_activity()
            getattr(self, route.handler)(url, rest, *args)
            return True
        return False

    # ----- HTTP entry points --------------------------------------------------

    def do_GET(self) -> None:
        """Serve pages, static files and read-only JSON endpoints."""
        if not self._dispatch(GET_ROUTES):
            self._record_http_activity()
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        """Handle JSON POST actions; schedule and request errors become 400s."""
        self._record_http_activity()
        try:
            request = self._request_json()
            if not self._dispatch(POST_ROUTES, request):
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except ScheduleValidationError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"errors": list(exc.errors)})
        except (OSError, RuntimeError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def log_message(self, format: str, *args: Any) -> None:
        print(f"SCHEDULE_GUI {self.address_string()} {format % args}")

    # ----- GET handlers -------------------------------------------------------

    def _get_live(self, url: SplitResult, _rest: str) -> None:
        """Return new Live-page points for the active run (polled; no activity)."""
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
            payload = self.live_cache.snapshot(Path(configured), parse_live_cursor(url.query))
        except OSError as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"run data could not be read: {exc}", "run": run})
            return
        progress = current_run_progress(self.run_directory, run)
        self._json(HTTPStatus.OK, {"run": run, "progress": progress, **payload})

    def _get_live_status(self, _url: SplitResult, _rest: str) -> None:
        run = current_run(self.run_directory)
        active = bool(run and run.get("state") in ACTIVE_RUN_STATES)
        self._json(HTTPStatus.OK, {"active": active, "run": run})

    def _get_page(self, url: SplitResult, _rest: str) -> None:
        self._send_html(PAGE_PATHS[url.path])

    def _get_editor(self, _url: SplitResult, _rest: str) -> None:
        self._send_html(self.editor_path)

    def _get_results(self, url: SplitResult, _rest: str) -> None:
        """List saved runs, or serve one run's data or a listed file."""
        results = self._results_directory()
        if url.path == "/api/results":
            self._json(HTTPStatus.OK, {
                "station_directory": results.name,
                "runs": list_runs(results, exclude=self._active_result_directory()),
            })
            return
        parts = [unquote(part) for part in url.path[len("/api/results/"):].split("/")]
        directory = saved_run_directory(results, parts[0]) if parts and parts[0] else None
        if directory is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "run not found"})
            return
        if parts[1:] == ["data"]:
            self._send_run_data(directory)
            return
        if len(parts) == 3 and parts[1] == "files":
            target = run_file(directory, parts[2])
            if target is not None:
                self._send_bytes(HTTPStatus.OK, target.read_bytes(), DOWNLOAD_TYPES[target.suffix])
                return
        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _active_result_directory(self) -> Path | None:
        """The result directory of the active run, which is not yet listable."""
        run = current_run(self.run_directory)
        active = run.get("result_directory") if run and run.get("state") in ACTIVE_RUN_STATES else None
        return Path(active) if active else None

    def _send_run_data(self, directory: Path) -> None:
        data = load_run(directory)
        appended, _ = data.points_since(None)
        self._json(HTTPStatus.OK, {
            "name": directory.name,
            "appended": appended,
            "stats": data.statistics(),
            "files": run_files(directory),
        })

    def _get_static(self, _url: SplitResult, rest: str) -> None:
        """Serve one vendored file directly inside STATIC_DIRECTORY by exact name."""
        name = unquote(rest)
        allowed = {
            path.name: path for path in STATIC_DIRECTORY.iterdir()
            if path.is_file() and path.suffix in STATIC_CONTENT_TYPES
        } if STATIC_DIRECTORY.is_dir() else {}
        path = allowed.get(name)
        if path is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        self._send_bytes(HTTPStatus.OK, path.read_bytes(), STATIC_CONTENT_TYPES[path.suffix])

    def _get_schedule_list(self, _url: SplitResult, _rest: str) -> None:
        self._json(HTTPStatus.OK, {"schedules": shared_schedule_choices(self.schedule_directory)})

    def _get_metadata(self, _url: SplitResult, _rest: str) -> None:
        # A preview must not rewrite the public equipment record in saved_data/.
        self._json(HTTPStatus.OK, editor_metadata(
            self.hostname, refresh_public_equipment=not self.preview_mode
        ))

    def _get_current_run(self, _url: SplitResult, _rest: str) -> None:
        self._json(HTTPStatus.OK, {"run": current_run(self.run_directory)})

    def _get_schedule(self, _url: SplitResult, rest: str) -> None:
        """Return one saved schedule's rows and validation summary."""
        try:
            path = self._schedule_path(unquote(rest))
            rows = load_schedule_rows(path)
            _, summary = validate_rows(rows)
            self._json(HTTPStatus.OK, {
                "name": path.name,
                "display_name": friendly_schedule_name(path.name),
                "rows": rows,
                "summary": summary,
            })
        except FileNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "schedule not found"})
        except (OSError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    # ----- POST handlers ------------------------------------------------------

    def _post_validate(self, _url: SplitResult, _rest: str, request: dict[str, Any]) -> None:
        _, summary = validate_rows(request.get("rows"))
        self._json(HTTPStatus.OK, {"valid": True, "summary": summary})

    def _post_save(self, _url: SplitResult, _rest: str, request: dict[str, Any]) -> None:
        """Save a schedule; any earlier preflight pass for it no longer counts."""
        destination, summary = save_schedule(
            self.schedule_directory,
            shared_schedule_filename(str(request.get("name", ""))),
            request.get("rows"),
        )
        self._json(HTTPStatus.OK, {"saved": destination.name, "summary": summary})
        self.preflight_receipts.pop(destination.name, None)

    def _post_preflight(self, _url: SplitResult, _rest: str, request: dict[str, Any]) -> None:
        if not self._hardware_disabled():
            self._stream_preflight(str(request.get("filename", "")))

    def _post_start_run(self, _url: SplitResult, _rest: str, request: dict[str, Any]) -> None:
        """Launch a detached run of a schedule whose preflight passed recently."""
        if self._hardware_disabled():
            return
        filename = str(request.get("filename", ""))
        path = self._schedule_path(filename)
        receipt = self.preflight_receipts.get(filename)
        if receipt is None or time.monotonic() - receipt > PREFLIGHT_MAX_AGE_SECONDS:
            raise RuntimeError("preflight must pass within five minutes before starting")
        if self.preflight_lock.locked() or self.wh_information_lock.locked():
            raise RuntimeError("another hardware operation is still running")
        with self.run_lock:
            result = launch_run(self.run_directory, path, water=schedule_uses_water(path))
        self.preflight_receipts.pop(filename, None)
        self._json(HTTPStatus.ACCEPTED, {"run": result})

    def _post_dismiss_run(self, _url: SplitResult, _rest: str, _request: dict[str, Any]) -> None:
        with self.run_lock:
            dismiss_current_run(self.run_directory)
        self._json(HTTPStatus.OK, {"dismissed": True})

    def _post_stop_run(self, _url: SplitResult, _rest: str, _request: dict[str, Any]) -> None:
        with self.run_lock:
            result = request_current_run_stop(self.run_directory)
        self._json(HTTPStatus.ACCEPTED, {"run": result})

    def _post_delete_results(self, _url: SplitResult, _rest: str, _request: dict[str, Any]) -> None:
        with self.run_lock:
            result = delete_current_stopped_results(self.run_directory)
        self._json(HTTPStatus.OK, {"run": result})

    def _post_wh_information(self, _url: SplitResult, _rest: str, _request: dict[str, Any]) -> None:
        """Read the water heater's CTA-2045 information unless hardware is busy."""
        if self._hardware_disabled():
            return
        if run_is_active(self.run_directory):
            self._json(HTTPStatus.CONFLICT, {"error": "Get WH Info is unavailable while a test is active"})
            return
        if self.preflight_lock.locked():
            self._json(HTTPStatus.CONFLICT, {"error": "Get WH Info cannot run during hardware preflight"})
            return
        if not self.wh_information_lock.acquire(blocking=False):
            self._json(HTTPStatus.CONFLICT, {"error": "a water-heater information request is already running"})
            return
        try:
            self._json(HTTPStatus.OK, read_wh_information())
        finally:
            self.wh_information_lock.release()

    # ----- hardware preflight stream -------------------------------------------

    def _preflight_conflict(self) -> str | None:
        """Return why preflight cannot start now, or None."""
        if run_is_active(self.run_directory):
            return "hardware preflight is unavailable while a test is active"
        if self.wh_information_lock.locked():
            return "hardware preflight cannot run during Get WH Info"
        return None

    def _stream_preflight(self, filename: str) -> None:
        """Run hardware preflight, streaming each check as one NDJSON line."""
        conflict = self._preflight_conflict()
        if conflict:
            self._json(HTTPStatus.CONFLICT, {"error": conflict})
            return
        path = self._schedule_path(filename)
        if not path.is_file():
            self._json(HTTPStatus.NOT_FOUND, {"error": "schedule not found"})
            return
        if not self.preflight_lock.acquire(blocking=False):
            self._json(HTTPStatus.CONFLICT, {"error": "another hardware preflight is already running"})
            return
        try:
            water = schedule_uses_water(path)
            arguments = ["--water"] if water else []
            preflight_args = build_preflight_parser().parse_args(arguments + ["--schedule", str(path)])
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self._run_streamed_preflight(filename, water, preflight_args)
        finally:
            self.preflight_lock.release()

    def _send_line(self, payload: dict[str, Any]) -> None:
        self.wfile.write((json.dumps(payload) + "\n").encode("utf-8"))
        self.wfile.flush()

    def _run_streamed_preflight(self, filename: str, water: bool, preflight_args: argparse.Namespace) -> None:
        """Stream start, check and summary lines; record a receipt on success."""
        try:
            self._send_line({"type": "start", "schedule": filename, "water": water})
            checks = run_preflight(preflight_args, on_check=self._report_check)
            failures = sum(not check.passed for check in checks)
            passed = len(checks) - failures
            print(f"PREFLIGHT_SUMMARY passed={passed} failed={failures} water={str(water).lower()}")
            self._send_line({"type": "summary", "passed": passed, "failed": failures, "water": water})
            if failures == 0:
                self.preflight_receipts[filename] = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._send_line({"type": "error", "error": f"{type(exc).__name__}: {exc}"})

    def _report_check(self, check: PreflightCheck) -> None:
        status = "PASS" if check.passed else "FAIL"
        print(f"PREFLIGHT_{status} {check.name}: {check.details}")
        self._send_line({
            "type": "check",
            "name": check.name,
            "passed": check.passed,
            "details": check.details,
        })


# ----- command line -----------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """Return the schedule GUI's argument parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument(
        "--idle-timeout-hours",
        type=positive_hours,
        default=DEFAULT_IDLE_TIMEOUT_HOURS,
        help="exit after this many hours without a GET or POST request",
    )
    parser.add_argument(
        "--run-directory", type=Path, default=None,
        help=f"GUI run status directory (default: {DEFAULT_RUN_DIRECTORY}; "
        f"with --preview: {PREVIEW_RUN_DIRECTORY})",
    )
    parser.add_argument(
        "--schedule-directory", type=Path, default=None,
        help=f"schedule CSV directory (default: {DEFAULT_SCHEDULE_DIRECTORY}; "
        f"with --preview: {PREVIEW_SCHEDULE_DIRECTORY}, seeded from the default)",
    )
    parser.add_argument(
        "--hostname", default=None,
        help="station identity to use, e.g. WH-station2 (default: this machine's "
        f"hostname, or {PREVIEW_HOSTNAME} with --preview)",
    )
    parser.add_argument(
        "--preview", action="store_true",
        help="view and edit schedules without a station: use separate preview "
        "directories and disable preflight, Start Run and Get WH Info",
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


@dataclass(frozen=True)
class GuiSettings:
    """Resolved server configuration derived from the command line."""

    hostname: str
    station_suffix: str
    schedule_directory: Path
    run_directory: Path
    preview: bool


def resolve_settings(
    args: argparse.Namespace, *, gethostname: Callable[[], str] = socket.gethostname
) -> GuiSettings:
    """Apply hostname and directory defaults for normal or preview mode.

    Raises:
        ValueError: if the hostname is not a WH-station<number> name.
    """
    hostname = args.hostname or (PREVIEW_HOSTNAME if args.preview else gethostname())
    default_schedules = PREVIEW_SCHEDULE_DIRECTORY if args.preview else DEFAULT_SCHEDULE_DIRECTORY
    default_runs = PREVIEW_RUN_DIRECTORY if args.preview else DEFAULT_RUN_DIRECTORY
    return GuiSettings(
        hostname=hostname,
        station_suffix=station_suffix_from_hostname(hostname),
        schedule_directory=args.schedule_directory or default_schedules,
        run_directory=args.run_directory or default_runs,
        preview=args.preview,
    )


def seed_preview_schedules(destination: Path, source: Path = DEFAULT_SCHEDULE_DIRECTORY) -> None:
    """Copy the shared schedules into a new preview directory (first start only)."""
    if destination.exists():
        return
    destination.mkdir(parents=True)
    for schedule in sorted(source.glob("*.csv")):
        shutil.copy2(schedule, destination / schedule.name)


def build_handler(settings: GuiSettings) -> type[ScheduleGuiHandler]:
    """Return a handler subclass configured for one server."""
    return type(
        "ConfiguredScheduleGuiHandler",
        (ScheduleGuiHandler,),
        {
            "schedule_directory": settings.schedule_directory,
            "hostname": settings.hostname,
            "station_suffix": settings.station_suffix,
            "run_directory": settings.run_directory,
            "preview_mode": settings.preview,
        },
    )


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
    """Start the editor server and serve until idle timeout or Ctrl+C."""
    args = build_parser().parse_args()
    settings = resolve_settings(args)
    if settings.preview:
        seed_preview_schedules(settings.schedule_directory)
    server = ThreadingHTTPServer((args.host, args.port), build_handler(settings))
    if settings.preview:
        print(
            f"SCHEDULE_GUI_PREVIEW hostname={settings.hostname} "
            f"schedules={settings.schedule_directory} runs={settings.run_directory}"
        )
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
