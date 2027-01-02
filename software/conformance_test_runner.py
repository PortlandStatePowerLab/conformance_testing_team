#!/usr/bin/env python3
"""Orchestrate CTA control, power monitoring, and scheduled water draws."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, replace
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any, Iterator

# Preserve the documented direct-script launch while allowing package imports.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from software.results_config import ACTIVE_REMOTE, DEFAULT_RESULTS_ROOT

try:
    from software.cta.cta_operational_states import CUT_IN_STATES_BY_ACTION
    from software.reporting.conformance_report import RecordingWarning, generate_conformance_report
    from .scheduling.schedule_compiler import compile_cta_schedule
    from .scheduling.schedule_parser import (
        CUT_IN_RECOVERY_TIMEOUT_SECONDS,
        FHR_FINAL,
        FHR_ONE_HOUR_SECONDS,
        FHR_TEMP_DROP,
        TEMP_DROP_TYPES,
        ScheduleEvent,
        controller_outside_comm_mode,
        load_schedule,
    )
    from .sensors.sensor_configuration_loader import (
        load_sensor_configuration,
    )
    from .scheduling.xlsx_schedule_importer import import_xlsx_schedule
except ImportError:
    from software.cta.cta_operational_states import CUT_IN_STATES_BY_ACTION
    from software.reporting.conformance_report import RecordingWarning, generate_conformance_report
    from software.scheduling.schedule_compiler import compile_cta_schedule
    from software.scheduling.schedule_parser import (
        CUT_IN_RECOVERY_TIMEOUT_SECONDS,
        FHR_FINAL,
        FHR_ONE_HOUR_SECONDS,
        FHR_TEMP_DROP,
        TEMP_DROP_TYPES,
        ScheduleEvent,
        controller_outside_comm_mode,
        load_schedule,
    )
    from sensors.sensor_configuration_loader import load_sensor_configuration
    from software.scheduling.xlsx_schedule_importer import import_xlsx_schedule

from software.runtime.draw_recovery import DrawRecovery, STATE_FRESHNESS_SECONDS
from software.runtime.draw_stop_record import draw_cut_off_temperature_f, read_draw_stop_record
from software.runtime.first_cut_out_release import (
    POWER_FRESHNESS_SECONDS,
    FirstCutOutRelease,
    threshold_details,
)
from software.runtime.power_csv_reader import PowerCsvReader

from software.helpers.pacific_time import pacific_filename_timestamp, pacific_timestamp
from software.runtime import fhr_cycle
from software.reporting.ge_performance import assess_ge, assess_deferred
from software.station.equipment_metadata import FHR_ELEMENT_RELEASE_FIELD, fhr_release_on_element_cut_out
from software.station.station_identity import station_results_directory


SOFTWARE_DIRECTORY = Path(__file__).resolve().parent
CONFORMANCE_REPOSITORY = SOFTWARE_DIRECTORY.parent
ROOT_DIRECTORY = CONFORMANCE_REPOSITORY.parent
DEFAULT_MASTER_SCHEDULE = SOFTWARE_DIRECTORY / "schedules" / "conformance_test_schedule_main.xlsx"
DEFAULT_CANONICAL_SCHEDULE = SOFTWARE_DIRECTORY / "schedules" / "conformance_test_schedule.csv"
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
DEFAULT_PRESTART_SECONDS = 15.0
DEFAULT_GIT_PUSH_RETRIES = 5
DEFAULT_GIT_TIMEOUT_SECONDS = 60.0
GUI_STAGE_PATH_ENV = "CONFORMANCE_GUI_STAGE_PATH"
GUI_PROGRESS_FILENAME = "runner_progress.json"
GUI_PROGRESS_INTERVAL_SECONDS = 5.0
# DOE first-hour rating without internal tank sensors: the first draw starts
# 5 minutes after the cut-out that follows the preconditioning (Cut-in) draw.
FHR_FIRST_DRAW_DELAY_SECONDS = 5 * 60


def _archive_station_equipment(
    run_directory: Path,
    *,
    hostname: str | None = None,
    equipment_directory: Path = DEFAULT_EQUIPMENT_DIRECTORY,
) -> Path | None:
    """Save only the public equipment fields in a new run."""
    active_hostname = hostname or socket.gethostname()
    try:
        from software.station.station_identity import station_number

        number = station_number(active_hostname)
    except ValueError:
        return None
    source = equipment_directory / f"WH-station{number}.json"
    if not source.is_file():
        return None
    from software.station.equipment_metadata import generate_public_equipment

    public_directory = (
        equipment_directory.parent.parent / "equipment"
        if equipment_directory.parent.name == "private"
        else equipment_directory.parent / "public_equipment"
    )
    snapshot = generate_public_equipment(source, public_directory)
    destination = run_directory / "equipment.json"
    destination.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return destination


def _archive_station_calibration(
    run_directory: Path,
    *,
    hostname: str | None = None,
    calibration_directory: Path = DEFAULT_CALIBRATION_DIRECTORY,
) -> Path | None:
    """Save public calibration values while keeping the local record private."""
    active_hostname = hostname or socket.gethostname()
    try:
        from software.station.station_identity import station_number

        number = station_number(active_hostname)
    except ValueError:
        return None
    source = calibration_directory / f"WH-station{number}.json"
    if not source.is_file():
        return None
    from software.station.calibration_metadata import public_calibration_snapshot

    calibration = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(calibration, dict):
        raise ValueError("station calibration JSON must contain an object")
    equipment_path = run_directory / "equipment.json"
    equipment = (
        json.loads(equipment_path.read_text(encoding="utf-8"))
        if equipment_path.is_file() else None
    )
    snapshot = public_calibration_snapshot(calibration, equipment)
    destination = run_directory / "station_calibration.json"
    destination.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    return destination


def _write_gui_stage(state: str, message: str, **details: Any) -> None:
    """Publish an optional GUI lifecycle marker without coupling to the GUI."""
    configured = os.environ.get(GUI_STAGE_PATH_ENV)
    if not configured:
        return
    path = Path(configured)
    temporary = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps({"state": state, "message": message, **details}) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError as exc:
        print(f"GUI_STAGE_WARNING {exc}", file=sys.stderr)
        temporary.unlink(missing_ok=True)


def _write_gui_progress(progress: dict[str, Any]) -> None:
    """Publish schedule progress next to the GUI stage file, if the GUI launched this run.

    Progress has its own file so frequent updates never replace stage messages.
    """
    configured = os.environ.get(GUI_STAGE_PATH_ENV)
    if not configured:
        return
    path = Path(configured).with_name(GUI_PROGRESS_FILENAME)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(
            json.dumps({**progress, "updated_at": pacific_timestamp()}) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError as exc:
        print(f"GUI_PROGRESS_WARNING {exc}", file=sys.stderr)
        temporary.unlink(missing_ok=True)


def _cta_communication_warnings(run_directory: Path) -> list[str]:
    """Return concise CTA NAK warnings for a failed GUI run."""
    path = run_directory / "cta_events.csv"
    if not path.is_file():
        return []
    warnings: list[str] = []
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("event") not in {"link_nak", "application_nak"}:
                    continue
                layer = (
                    "Link NAK" if row["event"] == "link_nak" else "Application NAK"
                )
                command = row.get("command") or "unknown command"
                reason = row.get("nak_reason") or "No reason given"
                warnings.append(f"{layer} for {command}: {reason}")
    except (OSError, csv.Error):
        return []
    return warnings


def _run_git(
    repository: Path,
    arguments: list[str],
    *,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run Git without allowing an unattended test station to prompt."""
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *arguments],
        cwd=repository,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )


def verify_results_repository(repository: Path, remote: str = "origin", branch: str = "main") -> None:
    """Check local configuration without contacting GitHub or exposing credentials."""
    def read_git(*arguments: str) -> str:
        result = _run_git(repository, list(arguments))
        if result.returncode:
            raise RuntimeError(f"Cannot verify Git {arguments[0]} in {repository}")
        return result.stdout.strip()

    if Path(read_git("rev-parse", "--show-toplevel")).resolve() != repository.resolve():
        raise RuntimeError(f"{repository} must be an independent results repository")
    if read_git("branch", "--show-current") != branch:
        raise RuntimeError(f"Check out {branch} in {repository} before running a test")
    expected = {
        prefix + ACTIVE_REMOTE.lower()
        for prefix in ("git@github.com:", "ssh://git@github.com/", "https://github.com/")
    }
    for options in ([], ["--push"]):
        url = read_git("remote", "get-url", *options, "--all", remote)
        if url.lower().rstrip("/").removesuffix(".git") not in expected:
            raise RuntimeError(f"Expected {remote} to fetch and push only github.com/{ACTIVE_REMOTE}")


def publish_run_results(
    run_directory: Path,
    test_name: str,
    *,
    repository: Path = DEFAULT_RESULTS_ROOT,
    remote: str = "origin",
    branch: str = "main",
    push_retries: int = DEFAULT_GIT_PUSH_RETRIES,
) -> bool:
    """Commit one run and publish it, retrying concurrent station pushes."""
    from software.station.station_identity import station_number

    repository = repository.resolve()
    run_directory = run_directory.resolve()
    try:
        run_path = run_directory.relative_to(repository)
        number = station_number()
    except ValueError as exc:
        print(f"GIT_PUBLISH_ERROR {exc}", file=sys.stderr)
        return False

    pathspec = run_path.as_posix()
    try:
        verify_results_repository(repository, remote, branch)

        added = _run_git(repository, ["add", "--", pathspec])
        if added.returncode != 0:
            raise RuntimeError(added.stderr.strip() or added.stdout.strip())

        committed = _run_git(
            repository,
            [
                "commit",
                "--only",
                "-m",
                f"{test_name} run WH-{number}",
                "--",
                pathspec,
            ],
        )
        if committed.returncode != 0:
            output = f"{committed.stdout}\n{committed.stderr}".lower()
            if "nothing to commit" in output:
                print(f"GIT_PUBLISH_SKIPPED no changes in {pathspec}")
                return True
            raise RuntimeError(committed.stderr.strip() or committed.stdout.strip())

        for attempt in range(1, push_retries + 1):
            pulled = _run_git(
                repository,
                ["pull", "--rebase", "--autostash", remote, branch],
            )
            if pulled.returncode != 0:
                raise RuntimeError(pulled.stderr.strip() or pulled.stdout.strip())

            pushed = _run_git(repository, ["push", remote, branch])
            if pushed.returncode == 0:
                print(f"GIT_PUBLISH_COMPLETE {pathspec}")
                return True
            if attempt < push_retries:
                print(
                    f"GIT_PUSH_RETRY attempt {attempt + 1} of {push_retries}",
                    file=sys.stderr,
                )

        raise RuntimeError(pushed.stderr.strip() or pushed.stdout.strip())
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        print(
            f"GIT_PUBLISH_ERROR results remain saved locally: {exc}",
            file=sys.stderr,
        )
        return False


def _generate_energy_take_plot(run_directory: Path) -> Path | None:
    from software.plots.run_plot import plot_run

    return plot_run(
        run_directory,
        output_path=run_directory / "energy_take_power.png",
    )[1]


def _generate_energy_take_water_plot(run_directory: Path) -> Path | None:
    from software.plots.run_plot_water import plot_run_with_water

    return plot_run_with_water(
        run_directory,
        output_path=run_directory / "energy_take_power_water.png",
    )[1]


def _has_recorded_water_flow(run_directory: Path) -> bool:
    """Select the water plot only when raw draw data records positive flow."""
    for path in run_directory.glob("water_draw_*.csv"):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    flow = float(row.get("flow_gpm", ""))
                except (TypeError, ValueError):
                    continue
                if math.isfinite(flow) and flow > 0:
                    return True
    return False


def _generate_selected_energy_take_plot(run_directory: Path) -> Path | None:
    if _has_recorded_water_flow(run_directory):
        return _generate_energy_take_water_plot(run_directory)
    return _generate_energy_take_plot(run_directory)


def _generate_state_verification_plot(run_directory: Path) -> Path | None:
    from software.plots.state_verification_plot import plot_state_verification

    return plot_state_verification(
        run_directory,
        output_path=run_directory / "operational_state_verification.png",
    )[1]


def _generate_temperature_power_water_plot(run_directory: Path) -> Path | None:
    if not _has_recorded_water_flow(run_directory):
        return None

    from software.plots.generate_temperature_power_water_plot import generate, load_hot_temperature

    if not load_hot_temperature(run_directory):
        return None
    return generate(run_directory, output_path=run_directory / "temperature_power_water.png")


def _generate_phase_summary(run_directory: Path) -> Path | None:
    from software.plots.phase_summary_plot import plot_phase_summary

    return plot_phase_summary(
        run_directory,
        output_path=run_directory / "phase_summary.png",
    )[1]


def _generate_water_draw_temperature_plot(run_directory: Path) -> Path | None:
    from software.plots.water_draw_temperature import load_draws
    from software.plots.water_draw_temperature_dynamic import generate

    if not load_draws(run_directory):
        return None
    return generate(run_directory)


def _generate_event_timeline(run_directory: Path) -> Path | None:
    from software.reporting.event_timeline import plot_event_timeline

    return plot_event_timeline(
        run_directory,
        output_path=run_directory / "event_timeline.png",
        csv_output_path=run_directory / "event_timeline.csv",
    )[1]


def generate_final_outputs(
    run_directory: Path,
    *,
    output_stream: IO[str] | None = None,
    error_stream: IO[str] | None = None,
) -> None:
    """Generate independent report artifacts after all run files are closed."""
    output_stream = output_stream or sys.stdout
    error_stream = error_stream or sys.stderr
    tasks = (
        ("CONFORMANCE_REPORT", lambda: generate_conformance_report(run_directory)),
        (
            "ENERGY_TAKE_PLOT",
            lambda: _generate_selected_energy_take_plot(run_directory),
        ),
        (
            "TEMPERATURE_POWER_WATER_PLOT",
            lambda: _generate_temperature_power_water_plot(run_directory),
        ),
        (
            "WATER_DRAW_TEMPERATURE_PLOT",
            lambda: _generate_water_draw_temperature_plot(run_directory),
        ),
        (
            "STATE_VERIFICATION_PLOT",
            lambda: _generate_state_verification_plot(run_directory),
        ),
        (
            "PHASE_SUMMARY",
            lambda: _generate_phase_summary(run_directory),
        ),
        (
            "EVENT_TIMELINE",
            lambda: _generate_event_timeline(run_directory),
        ),
    )
    for label, generate in tasks:
        try:
            path = generate()
            print(f"{label} {path}" if path is not None else f"{label}_SKIPPED no data",
                  file=output_stream, flush=True)
        except Exception as artifact_error:
            print(
                f"{label}_ERROR {type(artifact_error).__name__}: {artifact_error}",
                file=error_stream,
                flush=True,
            )

RUN_EVENT_COLUMNS = (
    "timestamp_pacific",
    "test_elapsed_seconds",
    "event_id",
    "event",
    "status",
    "details",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def finite_positive(value: str) -> float:
    parsed = float(value)
    if not parsed > 0 or parsed == float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return parsed


def safe_identifier(value: str) -> str:
    sanitized = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in value
    ).strip("_")
    if not sanitized:
        raise argparse.ArgumentTypeError("must contain a letter or number")
    return sanitized


def schedule_summary(events: list[ScheduleEvent]) -> dict[str, Any]:
    test_end = next(
        event
        for event in events
        if event.event_type == "test" and event.action == "end"
    )
    return {
        "enabled_events": len(events),
        "cta_events": sum(event.event_type == "cta" for event in events),
        "water_draws": sum(event.event_type == "water_draw" for event in events),
        "duration_seconds": test_end.offset_seconds,
        "dependent_end": test_end.dependent_end,
        "duration_estimated": test_end.dependent_end,
    }


def clock_text(seconds: float) -> str:
    """Format a nonnegative duration as HH:MM:SS."""
    total_seconds = max(0, int(math.ceil(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{remaining_seconds:02d}"


def progress_fields(events: list[ScheduleEvent], elapsed_seconds: float) -> dict[str, Any]:
    """Return schedule progress values shared by the terminal line and the GUI."""
    test_end = next(
        event
        for event in events
        if event.event_type == "test" and event.action == "end"
    )
    duration = test_end.offset_seconds
    effective_elapsed = min(max(elapsed_seconds, 0.0), float(duration))
    phase = events[0].phase or "unspecified"
    for event in events:
        if not event.dependent_end and event.offset_seconds <= elapsed_seconds and event.phase:
            phase = event.phase
    next_event = next(
        (event for event in events if event.offset_seconds > elapsed_seconds),
        None,
    )
    return {
        "percent": 100.0 if duration == 0 else effective_elapsed / duration * 100.0,
        "elapsed_seconds": effective_elapsed,
        "remaining_seconds": duration - effective_elapsed,
        "remaining_is_estimate": test_end.dependent_end,
        "phase": phase,
        "next_event_id": None if next_event is None else next_event.event_id,
        "next_event_in_seconds": None if next_event is None else next_event.offset_seconds - elapsed_seconds,
    }


def progress_text(
    events: list[ScheduleEvent],
    elapsed_seconds: float,
    *,
    status: str = "running",
    bar_width: int = 20,
) -> str:
    """Build one human-readable progress line for a validated schedule."""
    progress = progress_fields(events, elapsed_seconds)
    percentage = progress["percent"]
    completed_cells = min(bar_width, max(0, int(percentage / 100.0 * bar_width)))
    bar_text = f"[{'#' * completed_cells}{'-' * (bar_width - completed_cells)}] {percentage:5.1f}%"
    if progress["next_event_id"] is None:
        next_text = "none"
    else:
        next_text = f"{progress['next_event_id']} in {clock_text(progress['next_event_in_seconds'])}"

    fields = [
        bar_text,
        f"elapsed {clock_text(progress['elapsed_seconds'])}",
        f"{'estimated ' if progress['remaining_is_estimate'] else ''}remaining {clock_text(progress['remaining_seconds'])}",
        f"phase {progress['phase']}",
        f"next {next_text}",
        f"status {status}",
    ]
    if elapsed_seconds < 0:
        fields.insert(1, f"starts in {clock_text(-elapsed_seconds)}")
    return " | ".join(fields)


class ProgressReporter:
    """Render live terminal progress without flooding redirected output."""

    _GREEN = "\x1b[32m"
    _RESET_COLOR = "\x1b[0m"

    def __init__(
        self,
        events: list[ScheduleEvent],
        *,
        stream: IO[str] | None = None,
    ) -> None:
        self._events = events
        self._stream = stream or sys.stdout
        self._interactive = bool(self._stream.isatty())
        self._minimum_interval = 1.0 if self._interactive else 60.0
        self._last_update = float("-inf")
        self._last_gui_update = float("-inf")
        self._finished = False

    def update(
        self,
        elapsed_seconds: float,
        *,
        status: str = "running",
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        # The GUI Live page gets progress every few seconds, independent of the
        # terminal line (which is written only once a minute when redirected).
        if force or now - self._last_gui_update >= GUI_PROGRESS_INTERVAL_SECONDS:
            _write_gui_progress({**progress_fields(self._events, elapsed_seconds), "status": status})
            self._last_gui_update = now
        if not force and now - self._last_update < self._minimum_interval:
            return
        line = progress_text(self._events, elapsed_seconds, status=status)
        if self._interactive:
            terminal_width = shutil.get_terminal_size(fallback=(80, 24)).columns
            # Leave the final terminal column unused so an exact-width line
            # cannot wrap when the cursor reaches the right edge.
            available_width = max(1, terminal_width - 1)
            fitted = line[:available_width]
            self._stream.write(
                "\r\x1b[2K" + self._GREEN + fitted + self._RESET_COLOR
            )
        else:
            self._stream.write(line + "\n")
        self._stream.flush()
        self._last_update = now

    def finish(self, elapsed_seconds: float, status: str) -> None:
        if self._finished:
            return
        self.update(elapsed_seconds, status=status, force=True)
        if self._interactive:
            self._stream.write("\n")
            self._stream.flush()
        self._finished = True


class RunEventLogger:
    def __init__(self, path: Path, start_monotonic: float) -> None:
        self._start_monotonic = start_monotonic
        self._handle = path.open("x", encoding="utf-8", newline="")
        self._writer = csv.DictWriter(self._handle, fieldnames=RUN_EVENT_COLUMNS)
        self._writer.writeheader()
        self._handle.flush()

    def record(
        self,
        event: str,
        status: str,
        *,
        event_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self._writer.writerow(
            {
                "timestamp_pacific": pacific_timestamp(),
                "test_elapsed_seconds": f"{time.monotonic() - self._start_monotonic:.3f}",
                "event_id": event_id,
                "event": event,
                "status": status,
                "details": json.dumps(details or {}, separators=(",", ":")),
            }
        )
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


@dataclass
class ManagedProcess:
    name: str
    process: subprocess.Popen[str]
    log_handle: IO[str]
    event_id: str = ""

    def close_log(self) -> None:
        self.log_handle.close()


@dataclass(frozen=True)
class CtaLogUpdate:
    event: str
    event_id: str
    command: str
    result: str
    operational_state: int | None
    nak_reason: str = ""
    execution: str = ""

    def outcome_label(self) -> str:
        if not self.execution:
            return CTA_OUTCOME_LABELS.get(self.result, "failed")
        label = CTA_COMMAND_LABELS.get(self.result, CTA_OUTCOME_LABELS.get(self.result, "failed"))
        if self.execution == "application_error":
            label = f"application error ({self.result.replace('_', ' ')})"
        if self.result in {"nak", "application_nak"} and self.nak_reason:
            return f"{label} ({self.nak_reason})"
        return label


CTA_OUTCOME_LABELS = {
    "ok": "acknowledged",
    "nak": "rejected (NAK)",
    "timeout": "timed out",
    "no_ack_received": "received no acknowledgment",
}


CTA_COMMAND_LABELS = {
    "nak": "rejected at the link layer",
    "application_nak": "rejected by the application",
    "timeout": "application reply timed out, execution unknown",
    "no_ack_received": "no Link ACK, execution unknown",
    "invalid_response": "invalid reply, execution unknown",
    "serial_disconnected": "serial connection lost, execution unknown",
    "bad_crc": "checksum error during response wait, execution unknown",
    "send_error": "transmission failed or incomplete, execution unknown",
    "error": "controller error, execution unknown",
    "reboot_pending": "reboot pending, execution unknown",
    "payload_not_negotiated": "not sent (payload negotiation incomplete)",
    "payload_too_large": "not sent (payload too large)",
    "message_type_unsupported": "not sent (unsupported message type)",
    "invalid_command": "not sent (invalid command)",
}


class CtaEventReader:
    """Return newly appended CTA event-log rows without polling the CTA device."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._identity: tuple[int, int] | None = None
        self._offset = 0
        self._tail = b""
        self._header: list[str] | None = None

    @staticmethod
    def _lines(stream: IO[bytes], end: int) -> Iterator[str]:
        # A normal iterator EOF lets csv accept an unfinished quoted field.
        # Signal a temporary boundary instead, even inside a multiline row.
        while True:
            start = stream.tell()
            if start >= end:
                break
            line = stream.readline(end - start)
            if not line.endswith(b"\n"):
                break
            yield line.decode("utf-8-sig" if start == 0 else "utf-8")
        raise EOFError

    def read_new(self) -> list[CtaLogUpdate]:
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            return []
        with stream:
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
            offset, header = self._offset, self._header
            # A truncate and rewrite can pass the old offset between polls.
            if identity == self._identity and info.st_size >= offset:
                stream.seek(offset - len(self._tail))
                if stream.read(len(self._tail)) != self._tail:
                    offset, header = 0, None
                elif info.st_size == offset:
                    return []
            else:
                offset, header = 0, None
            stream.seek(offset)
            rows = csv.DictReader(self._lines(stream, info.st_size), fieldnames=header)
            updates: list[CtaLogUpdate] = []
            try:
                if header is None:
                    header = rows.fieldnames
                    offset = stream.tell()
                for row in rows:
                    updates.append(self._update(row))
                    offset = stream.tell()
            except EOFError:
                pass  # Resume at the last complete record on the next poll.
            tail_size = min(offset, 128)
            stream.seek(offset - tail_size)
            self._tail = stream.read(tail_size)
            self._identity, self._offset, self._header = identity, offset, header
            return updates

    @staticmethod
    def _update(row: dict[str, str]) -> CtaLogUpdate:
        state_text = (row.get("operational_state") or "").strip()
        try:
            state = int(state_text) if state_text else None
        except ValueError:
            state = None
        return CtaLogUpdate(
            event=(row.get("event") or "").strip(),
            event_id=(row.get("event_id") or "").strip(),
            command=(row.get("command") or "").strip(),
            result=(row.get("result") or "").strip().lower(),
            operational_state=state,
            nak_reason=(row.get("nak_reason") or "").strip(),
            execution=next(
                (field.partition("=")[2] for field in (row.get("details") or "").split()
                 if field.startswith("execution=")), ""
            ),
        )


class CutInStateError(RuntimeError):
    """Raised when Cut-in OpState tolerance is exhausted."""


class CutInStateTracker:
    FAILURE_LIMIT = 3

    def __init__(self, *, cut_in_state: int, cut_out_state: int) -> None:
        self.cut_in_state = cut_in_state
        self.cut_out_state = cut_out_state
        self.phase = "waiting_for_cta"
        self.consecutive_fives = 0
        self.consecutive_read_failures = 0
        self.consecutive_unexpected = 0

    def cta_completed(self) -> None:
        if self.phase == "waiting_for_cta":
            self.phase = "waiting_for_initial_cut_out"

    def read_failed(self) -> None:
        if self.phase in {"waiting_for_cta", "complete"}:
            return
        self.consecutive_read_failures += 1
        if self.consecutive_read_failures >= self.FAILURE_LIMIT:
            raise CutInStateError("three consecutive OpState read failures")

    def observe(self, state: int) -> str | None:
        if self.phase in {"waiting_for_cta", "complete"}:
            return None
        self.consecutive_read_failures = 0
        if state == 5:
            self.consecutive_fives += 1
            self.consecutive_unexpected = 0
            if self.consecutive_fives >= self.FAILURE_LIMIT:
                raise CutInStateError("three consecutive OpState 5 readings")
            return None

        self.consecutive_fives = 0
        target = (
            self.cut_out_state
            if self.phase in {"waiting_for_initial_cut_out", "recovering_to_cut_out"}
            else self.cut_in_state
        )
        hold_states = {
            "waiting_for_initial_cut_out": {0, 1, self.cut_in_state},
            "drawing_to_cut_in": {self.cut_out_state},
            "recovering_to_cut_out": {self.cut_in_state},
        }[self.phase]
        if state == target:
            self.consecutive_unexpected = 0
            if self.phase == "waiting_for_initial_cut_out":
                self.phase = "drawing_to_cut_in"
                return "start_draw"
            if self.phase == "drawing_to_cut_in":
                self.phase = "recovering_to_cut_out"
                return "stop_draw"
            self.phase = "complete"
            return "complete"
        if state in hold_states:
            self.consecutive_unexpected = 0
            return None

        self.consecutive_unexpected += 1
        if self.consecutive_unexpected >= self.FAILURE_LIMIT:
            raise CutInStateError("three consecutive unexpected OpState readings")
        return None


def start_process(
    name: str,
    command: list[str],
    *,
    log_path: Path,
    cwd: Path,
    environment: dict[str, str] | None = None,
    stdin_pipe: bool = False,
    event_id: str = "",
) -> ManagedProcess:
    log_handle = log_path.open("x", encoding="utf-8", buffering=1)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.PIPE if stdin_pipe else subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
    except BaseException:
        log_handle.close()
        raise
    return ManagedProcess(name, process, log_handle, event_id)


def wait_for_power_ready(
    process: ManagedProcess,
    output_csv: Path,
    *,
    timeout_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        return_code = process.process.poll()
        if return_code is not None:
            raise RuntimeError(
                f"power monitor exited before ready with code {return_code}"
            )
        if output_csv.exists() and output_csv.stat().st_size > 0:
            return
        time.sleep(0.1)
    raise TimeoutError("power monitor did not create its CSV before startup timeout")


def stop_process(
    managed: ManagedProcess,
    *,
    timeout_seconds: float,
    logger: RunEventLogger,
) -> None:
    if managed.process.poll() is None:
        managed.process.terminate()
        try:
            managed.process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            logger.record(
                "process_kill",
                "forced",
                event_id=managed.event_id,
                details={"process": managed.name},
            )
            managed.process.kill()
            managed.process.wait(timeout=5)
    managed.close_log()


def stop_water_draw_at_test_end(
    active_draw: ManagedProcess,
    *,
    timeout_seconds: float,
    logger: RunEventLogger,
) -> None:
    """Close an active draw when the test reaches its hard end boundary."""
    event_id = active_draw.event_id
    stop_process(active_draw, timeout_seconds=timeout_seconds, logger=logger)
    logger.record(
        "water_draw_test_end_cutoff",
        "stopped",
        event_id=event_id,
        details={"reason": "test_end_reached"},
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--master-schedule", type=Path, default=DEFAULT_MASTER_SCHEDULE
    )
    parser.add_argument(
        "--canonical-schedule-output",
        type=Path,
        default=DEFAULT_CANONICAL_SCHEDULE,
        help="CSV generated when --master-schedule is an XLSX workbook",
    )
    parser.add_argument("--results-root", type=Path, default=DEFAULT_RESULTS_ROOT)
    parser.add_argument("--run-id", type=safe_identifier)
    parser.add_argument(
        "--test-name",
        type=safe_identifier,
        help="friendly test name used for publishing; defaults to the schedule filename",
    )
    parser.add_argument("--cta-controller-dir", type=Path, default=DEFAULT_CTA_DIRECTORY)
    parser.add_argument("--cta-binary", type=Path, default=DEFAULT_CTA_BINARY)
    parser.add_argument("--cta-schedule", type=Path, default=DEFAULT_CTA_SCHEDULE)
    parser.add_argument(
        "--sensor-configuration",
        "--sensor-calibration",
        dest="sensor_configuration",
        type=Path,
        help=(
            "water-sensor configuration JSON containing electrical and/or "
            "sensor_ranges overrides; nominal values are used when omitted"
        ),
    )
    parser.add_argument(
        "--prestart-seconds",
        type=finite_positive,
        default=DEFAULT_PRESTART_SECONDS,
        help="time from process startup to official test time zero",
    )
    parser.add_argument(
        "--startup-timeout-seconds", type=finite_positive, default=15.0
    )
    parser.add_argument(
        "--shutdown-timeout-seconds", type=finite_positive, default=30.0
    )
    parser.add_argument(
        "--run-hardware",
        action="store_true",
        help="launch the controller and hardware processes; otherwise validate only",
    )
    parser.add_argument(
        "--enable-water-output",
        action="store_true",
        help="pass --enable-output to scheduled water draws",
    )
    parser.add_argument(
        "--disable-outside-communication-heartbeat",
        action="store_true",
        help=(
            "run the CTA controller in manual outside-communication mode"
        ),
    )
    parser.add_argument(
        "--no-publish-results",
        action="store_true",
        help="save results locally without committing and pushing them to GitHub",
    )
    return parser


def _create_run_directory(
    results_root: Path,
    requested_id: str | None,
    master_schedule: Path,
) -> Path:
    schedule_name = safe_identifier(master_schedule.stem)
    run_id = requested_id or f"{schedule_name}_{pacific_filename_timestamp()}"
    run_directory = (results_root / run_id).resolve()
    run_directory.mkdir(parents=True, exist_ok=False)
    return run_directory


def _launch_water_draw(
    event: ScheduleEvent,
    run_directory: Path,
    *,
    enable_output: bool,
    sensor_configuration: Path | None,
    station_calibration: Path | None = None,
    equipment_configuration: Path | None = None,
    stop_temp_f: float | None = None,
    credit_after: float | None = None,
) -> ManagedProcess:
    output_csv = run_directory / f"{event.event_id}.csv"
    command = [
        sys.executable,
        "-m",
        "software.monitoring.water_draw_monitor",
        "--event-id",
        event.event_id,
        "--draw-type",
        (
            "temp_drop"
            if getattr(event, "draw_type", "volume") in TEMP_DROP_TYPES | {FHR_FINAL}
            else "cut_in" if getattr(event, "draw_type", "volume") == "cut-in"
            else "volume"
        ),
        "--output-csv",
        str(output_csv),
        "--sample-interval-seconds",
        "0.5",
    ]
    if getattr(event, "draw_type", "volume") == FHR_FINAL:
        # DOE FHR final draw: at least 30 s, then stop at the previous draw's cut-off.
        if stop_temp_f is None or not math.isfinite(stop_temp_f):
            raise RuntimeError("FHR Final draw requires the previous draw's cut-off temperature")
        command.extend([
            "--stop-rule", "cutoff",
            "--stop-temp-f", str(stop_temp_f),
            "--max-run-minutes", str(event.max_draw_minutes),
        ])
    elif getattr(event, "draw_type", "volume") in TEMP_DROP_TYPES:
        if equipment_configuration is None:
            raise RuntimeError("Temp Drop draw requires station equipment configuration")
        equipment = json.loads(equipment_configuration.read_text(encoding="utf-8"))
        setpoint = equipment.get("temperature_setpoint_f")
        if isinstance(setpoint, bool) or not isinstance(setpoint, (int, float)) or not math.isfinite(float(setpoint)):
            raise RuntimeError("Temp Drop draw requires finite equipment temperature_setpoint_f")
        command.extend([
            "--temp-set-f", str(setpoint),
            "--temp-drop-f", str(event.temp_drop_f),
            "--max-run-minutes", str(event.max_draw_minutes),
        ])
        command.extend(["--stop-rule", "peak"])
        if stop_temp_f is not None:
            command.extend(["--credit-cutoff-f", str(stop_temp_f)])
            if credit_after is not None:
                command.extend(["--credit-after", str(credit_after)])
    elif getattr(event, "draw_type", "volume") == "cut-in":
        command.extend(["--max-run-minutes", str(event.max_draw_minutes)])
    else:
        command.extend(["--target-gal", str(event.target_volume_gal)])
    if sensor_configuration is not None:
        command.extend(["--sensor-configuration", str(sensor_configuration)])
    if station_calibration is not None:
        command.extend(["--station-calibration", str(station_calibration)])
    if enable_output:
        command.append("--enable-output")
    return start_process(
        "water_draw",
        command,
        log_path=run_directory / f"{event.event_id}.log",
        cwd=CONFORMANCE_REPOSITORY,
        event_id=event.event_id,
    )


def prepare_master_schedule(
    source: Path,
    canonical_output: Path,
) -> Path:
    """Return a validated canonical CSV, importing XLSX when necessary."""
    suffix = source.suffix.lower()
    if suffix == ".xlsx":
        return import_xlsx_schedule(source, canonical_output)
    if suffix == ".csv":
        load_schedule(source)
        return source
    raise ValueError("master schedule must be a .xlsx or .csv file")


def run_hardware_test(
    args: argparse.Namespace,
    events: list[ScheduleEvent],
    canonical_schedule: Path,
) -> Path:
    if not sys.platform.startswith("linux"):
        raise RuntimeError("--run-hardware is supported only on the Linux test station")
    automatic_fhr = any(getattr(event, "fhr_enabled", False) for event in events)
    ge_requested = automatic_fhr and events[0].fhr_grid_emergency
    if automatic_fhr and not args.enable_water_output:
        raise ValueError("Automatic FHR requires water output to detect valve opening")
    deferred = next((e for e in events if e.event_type == "cta" and e.dependent_end), None)
    if (ge_requested or deferred) and args.cta_schedule.resolve() != (args.cta_controller_dir / "schedule.csv").resolve():
        raise ValueError("Dynamic FHR commands require the active controller schedule.csv")
    if not args.cta_binary.is_file():
        raise FileNotFoundError(f"CTA controller binary not found: {args.cta_binary}")
    if args.prestart_seconds < 0:
        raise ValueError("prestart-seconds must be nonnegative")
    if args.sensor_configuration is not None:
        load_sensor_configuration(args.sensor_configuration)

    if not args.no_publish_results:
        verify_results_repository(args.results_root)

    run_directory = _create_run_directory(
        station_results_directory(args.results_root),
        args.run_id,
        args.master_schedule,
    )
    recording = RecordingWarning(run_directory)

    def publish_stage(state: str, message: str, **details: Any) -> None:
        if recording.message:
            details["recording_warning"] = recording.message
        _write_gui_stage(state, message, **details)

    publish_stage(
        "running",
        "Preparing test hardware.",
        result_directory=str(run_directory),
    )
    archived_equipment = _archive_station_equipment(run_directory)
    from software.station.station_identity import station_number

    equipment_configuration = (
        DEFAULT_EQUIPMENT_DIRECTORY / f"WH-station{station_number(socket.gethostname())}.json"
        if archived_equipment is not None else None
    )
    archived_station_calibration = _archive_station_calibration(run_directory)
    if archived_equipment is None:
        print("EQUIPMENT_SNAPSHOT_WARNING station equipment not available", file=sys.stderr)
    # Whether FHR draws may start at element cut-out on this heater (see equipment README).
    fhr_element_release = True
    if any(event.draw_type in TEMP_DROP_TYPES for event in events):
        if archived_equipment is None:
            raise RuntimeError("Temp Drop schedule requires station equipment configuration")
        equipment = json.loads(equipment_configuration.read_text(encoding="utf-8"))
        setpoint = equipment.get("temperature_setpoint_f")
        if isinstance(setpoint, bool) or not isinstance(setpoint, (int, float)) or not math.isfinite(float(setpoint)):
            raise RuntimeError("Temp Drop schedule requires finite temperature_setpoint_f")
        try:
            fhr_element_release = fhr_release_on_element_cut_out(equipment)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
    if args.master_schedule.suffix.lower() == ".xlsx":
        shutil.copy2(args.master_schedule, run_directory / "master_schedule.xlsx")
    shutil.copy2(canonical_schedule, run_directory / "master_schedule.csv")
    archived_sensor_configuration: Path | None = None
    if args.sensor_configuration is not None:
        archived_sensor_configuration = (
            run_directory / "sensor_configuration.json"
        )
        shutil.copy2(args.sensor_configuration, archived_sensor_configuration)
    start_monotonic = time.monotonic()
    logger = RunEventLogger(run_directory / "orchestrator_events.csv", start_monotonic)
    power: ManagedProcess | None = None
    controller: ManagedProcess | None = None
    cta_event_reader = CtaEventReader(run_directory / "cta_events.csv")
    active_draw: ManagedProcess | None = None
    progress: ProgressReporter | None = None
    last_elapsed = -args.prestart_seconds
    outcome = "failed"
    failure_error: str | None = None

    dynamic_rows = []
    opened_epoch = None
    ge_scheduled = False
    ge_samples = []
    ge_end = None
    run_warnings = []
    sample_dir = tempfile.TemporaryDirectory() if automatic_fhr else None
    sample_path = Path(sample_dir.name) / "power.json" if sample_dir else None
    outside_comm_mode = controller_outside_comm_mode(events, args.disable_outside_communication_heartbeat)
    try:
        logger.record(
            "run_created",
            "ok",
            details={
                "run_directory": str(run_directory),
                "water_output_enabled": args.enable_water_output,
                "automatic_outside_communication": all(event.automatic_outside_communication for event in events),
                "outside_communication_heartbeat_enabled": outside_comm_mode == "auto",
                "controller_outside_comm_mode": outside_comm_mode,
            },
        )

        power_csv = run_directory / "power.csv"
        power = start_process(
            "power_monitor",
            [
                sys.executable,
                str(SOFTWARE_DIRECTORY / "monitoring" / "wh_power_monitor.py"),
                "--output-csv",
                str(power_csv),
                "--heartbeat-seconds",
                "60",
                *(["--live-sample", str(sample_path)] if sample_path else []),
            ],
            log_path=run_directory / "power_monitor.log",
            cwd=CONFORMANCE_REPOSITORY,
        )
        wait_for_power_ready(
            power, power_csv, timeout_seconds=args.startup_timeout_seconds
        )
        logger.record("power_monitor", "ready", details={"pid": power.process.pid})

        proposed_start = utc_now() + timedelta(seconds=args.prestart_seconds)
        test_start_utc = datetime.fromtimestamp(
            math.ceil(proposed_start.timestamp()), tz=timezone.utc
        )
        compile_cta_schedule(
            canonical_schedule,
            test_start=test_start_utc,
            controller_output=args.cta_schedule,
            preview_output=run_directory / "cta_schedule_preview.csv",
        )
        shutil.copy2(args.cta_schedule, run_directory / "cta_schedule_generated.csv")

        private_cta_directory = (
            CONFORMANCE_REPOSITORY / "saved_data" / "private" / "cta_information"
            / run_directory.parent.name / run_directory.name
        )
        private_cta_directory.mkdir(parents=True, exist_ok=True)
        equipment_id = (
            json.loads(archived_equipment.read_text(encoding="utf-8"))["equipment_id"]
            if archived_equipment is not None else ""
        )
        controller_environment = os.environ.copy()
        controller_environment.update(
            {
                "TZ": "America/Los_Angeles",
                "CTA_EQUIPMENT_ID": equipment_id,
                "CTA_PRIVATE_DEVICE_INFO_LOG_PATH": str(
                    private_cta_directory / "cta_device_information.csv"
                ),
                "CTA_EVENT_LOG_PATH": str(run_directory / "cta_events.csv"),
                "CTA_RAW_MESSAGE_LOG_PATH": str(
                    run_directory / "cta_raw_messages.csv"
                ),
                "CTA_COMMODITY_LOG_PATH": str(run_directory / "cta_commodity.csv"),
                "CTA_DEVICE_INFO_LOG_PATH": str(
                    run_directory / "cta_device_information.csv"
                ),
            }
        )
        controller = start_process(
            "cta_controller",
            [str(args.cta_binary), "--schedule", f"--outside-comm={outside_comm_mode}"],
            log_path=run_directory / "cta_controller.log",
            cwd=args.cta_controller_dir,
            environment=controller_environment,
            stdin_pipe=True,
        )
        time.sleep(1.0)
        if controller.process.poll() is not None:
            raise RuntimeError(
                f"CTA controller exited during startup with code {controller.process.returncode}"
            )
        logger.record(
            "cta_controller",
            "started",
            details={"pid": controller.process.pid},
        )

        seconds_until_start = (test_start_utc - utc_now()).total_seconds()
        test_start_monotonic = time.monotonic() + max(seconds_until_start, 0.0)
        logger._start_monotonic = test_start_monotonic
        logger.record(
            "test_start_scheduled",
            "pending",
            details={
                "test_start_pacific": pacific_timestamp(test_start_utc)
            },
        )

        draws = [event for event in events if event.event_type == "water_draw"]
        first_cta = min(
            (event for event in events if event.event_type == "cta"
             and not event.dependent_end and event.action != "outside_communication"),
            key=lambda event: event.source_row,
            default=None,
        )
        test_end = next(event for event in events if event.event_type == "test")
        cta_labels = {
            event.event_id: event.action.replace("_", " ").title()
            for event in events if event.event_type == "cta"
        }
        draw_labels = {
            event.event_id: f"{event.draw_type.title()} water draw" if event.draw_type else "Water draw"
            for event in draws
        }
        scheduled_steps = [
            {
                "label": cta_labels.get(event.event_id) or draw_labels.get(event.event_id) or "Test end",
                "offset_seconds": event.offset_seconds,
            }
            for event in sorted(events, key=lambda event: event.offset_seconds)
            if not event.dependent_end
        ]

        water_status = ""
        cta_status = ""
        running_details: dict[str, Any] = {}

        pending_cta = f"{cta_labels[deferred.event_id]} at first Temp Drop" if deferred else ""

        def publish_running(water_message: str | None = None, **details: Any) -> None:
            nonlocal water_status
            if water_message is not None:
                water_status = water_message
            running_details.update(details)
            publish_stage(
                "running", water_status or ("" if cta_status else "Hardware test is running."),
                cta_status=cta_status,
                pending_cta=pending_cta,
                result_directory=str(run_directory),
                test_start_at=test_start_utc.isoformat(),
                scheduled_steps=scheduled_steps,
                **running_details,
            )

        if deferred:
            logger.record("fhr_cta", "pending", event_id=deferred.event_id, details={"action": deferred.action})
        publish_running()
        dependent_draw_id = (
            max((event for event in draws if event.source_row < test_end.source_row), key=lambda event: event.source_row).event_id
            if test_end.dependent_end else None
        )
        progress = ProgressReporter(events)
        cta_command_results: dict[str, str] = {}
        cut_in_tracker: CutInStateTracker | None = None
        cut_in_event: ScheduleEvent | None = None
        cut_in_deadline: float | None = None
        cut_in_recovery_deadline: float | None = None
        released_draw_ids: set[str] = set()
        next_draw_index = 0
        recovery: DrawRecovery | None = None
        # FHR Temp Drop draws are released by the first heater cut-out instead of DrawRecovery.
        fhr_release: FirstCutOutRelease | None = None
        fhr_first_draw_at: float | None = None
        # DOE FHR one-hour end, used only when the schedule has an FHR Final draw.
        # The hour is timed from the start of the first FHR Temp Drop draw.
        fhr_final = next((draw for draw in draws if draw.draw_type == FHR_FINAL), None)
        fhr_hour_deadline: float | None = None
        fhr_hour_reached = False
        template = draws[-1] if automatic_fhr else None
        if automatic_fhr:
            if ge_requested:
                cta_labels[fhr_cycle.GE_ID] = "FHR Grid Emergency"
            auto_closed = None
            auto_start = None
            auto_open_pending = False
            auto_count = 0
            auto_final = False
            last_mode = None
            last_countdown = last_due = None
            ge_wait_until = None
        fhr_previous_cut_off_f: float | None = None
        power_reader = PowerCsvReader(power_csv)
        latest_power_watts: float | None = None
        latest_power_at: float | None = None
        latest_state: int | None = None
        latest_state_at: float | None = None
        test_started_logged = False

        while True:
            elapsed = time.monotonic() - test_start_monotonic
            last_elapsed = elapsed
            progress.update(elapsed)
            if not test_started_logged and elapsed >= 0:
                logger.record("test_started", "ok")
                test_started_logged = True

            if power.process.poll() is not None:
                raise RuntimeError(
                    f"power monitor exited unexpectedly with code {power.process.returncode}"
                )
            if controller.process.poll() is not None:
                raise RuntimeError(
                    f"CTA controller exited unexpectedly with code {controller.process.returncode}"
                )

            if (
                cut_in_tracker is None
                and next_draw_index < len(draws)
                and draws[next_draw_index].draw_type == "cut-in"
                and elapsed >= draws[next_draw_index].offset_seconds
            ):
                if first_cta is None:
                    raise RuntimeError("Cut-in water draw has no associated CTA command")
                cut_in_event = draws[next_draw_index]
                next_draw_index += 1
                cut_in_state, cut_out_state = CUT_IN_STATES_BY_ACTION[first_cta.action]
                if automatic_fhr:
                    cut_in_recovery_deadline = time.monotonic() + CUT_IN_RECOVERY_TIMEOUT_SECONDS
                cut_in_tracker = CutInStateTracker(
                    cut_in_state=cut_in_state,
                    cut_out_state=cut_out_state,
                )
                logger.record(
                    "cut_in_armed",
                    "waiting_for_cta",
                    event_id=cut_in_event.event_id,
                    details={
                        "cta_event_id": first_cta.event_id,
                        "cta_action": first_cta.action,
                        "cut_in_state": cut_in_state,
                        "cut_out_state": cut_out_state,
                    },
                )
                if first_cta.event_id in cta_command_results:
                    command_result = cta_command_results[first_cta.event_id]
                    if command_result != "ok":
                        outcome_label = CTA_OUTCOME_LABELS.get(command_result, "failed")
                        raise RuntimeError(
                            f"{cta_labels[first_cta.event_id]} {outcome_label} before {cut_in_event.event_id}"
                        )
                    cut_in_tracker.cta_completed()
                    publish_running("Cut-in draw waiting for initial cut-out")
                    logger.record(
                        "cut_in_waiting_for_initial_cut_out",
                        "waiting",
                        event_id=cut_in_event.event_id,
                    )
                else:
                    publish_running("Cut-in draw waiting for CTA acknowledgment")

            if recording.check_log():
                publish_running()

            for reading in power_reader.read_new():
                now = time.monotonic()
                latest_power_watts = reading.real_power_watts
                latest_power_at = now if reading.real_power_watts is not None else None
                if fhr_release is not None:
                    fhr_release.observe_power(reading.real_power_watts, now)

            if automatic_fhr:
                sample = fhr_cycle.read_sample(sample_path)
            for update in cta_event_reader.read_new():
                if update.event == "serial_recording_failed":
                    if recording.record(update.result):
                        publish_running()
                    continue
                command_label = cta_labels.get(update.event_id)
                if command_label:
                    if update.event == "command_sent":
                        cta_status = f"{command_label} dispatching"
                        publish_running()
                    elif update.event in {"command_completed", "command_exception", "command_rejected"}:
                        outcome_label = update.outcome_label()
                        cta_status = f"{command_label} {outcome_label}"
                        publish_running()
                if deferred and update.event_id == deferred.event_id and update.event in {
                    "command_sent", "command_completed", "command_rejected", "command_exception", "schedule_interrupted"
                }:
                    logger.record("fhr_cta", update.result or update.event, event_id=deferred.event_id,
                                  details={"action": deferred.action, "event": update.event})
                if ge_requested and update.event_id == fhr_cycle.GE_ID:
                    logger.record("fhr_ge", update.result or update.event, event_id=update.event_id,
                                  details={"event": update.event, "mode": last_mode})
                if update.event == "command_completed" and update.event_id:
                    cta_command_results[update.event_id] = update.result
                elif update.event in {"command_exception", "command_rejected"} and update.event_id:
                    cta_command_results[update.event_id] = "error"
                if update.event == "operational_state" and update.operational_state is not None:
                    latest_state = update.operational_state
                    latest_state_at = time.monotonic()
                    if fhr_release is not None:
                        fhr_release.observe_state(latest_state, latest_state_at)
                    if recovery is not None:
                        previous_phase = recovery.phase
                        recovery.observe(latest_state, latest_state_at)
                        if recovery.phase != previous_phase:
                            logger.record("draw_recovery_phase", recovery.phase,
                                          details={"operational_state": latest_state})
                            publish_running("Water draw recovery: " + recovery.phase.replace("_", " "))
                if update.command == "query_operational_state" and (
                    update.event == "query_exception"
                    or (update.event == "query_completed" and update.result != "ok")
                ):
                    latest_state = None
                    latest_state_at = None
                    if fhr_release is not None:
                        fhr_release.observe_state(5, time.monotonic())
                    if recovery is not None:
                        recovery.observe(5, time.monotonic())
                if cut_in_tracker is None or cut_in_event is None:
                    continue
                if (
                    cut_in_tracker.phase == "waiting_for_cta"
                    and update.event_id == first_cta.event_id
                    and update.event in {"command_completed", "command_exception", "command_rejected"}
                ):
                    if update.event != "command_completed" or update.result != "ok":
                        raise RuntimeError(
                            f"{cta_status} before {cut_in_event.event_id}"
                        )
                    cut_in_tracker.cta_completed()
                    publish_running("Cut-in draw waiting for initial cut-out")
                    logger.record(
                        "cut_in_waiting_for_initial_cut_out",
                        "waiting",
                        event_id=cut_in_event.event_id,
                    )
                    continue
                if cut_in_tracker.phase == "waiting_for_cta":
                    continue
                if (
                    update.command == "query_operational_state"
                    and (
                        update.event == "query_exception"
                        or (
                            update.event == "query_completed"
                            and update.result != "ok"
                        )
                    )
                ):
                    cut_in_tracker.read_failed()
                    continue
                if update.event != "operational_state" or update.operational_state is None:
                    continue

                if automatic_fhr and cut_in_tracker.phase == "waiting_for_initial_cut_out":
                    # Acknowledged preconditioning plus agreement between OpState
                    # and a fresh current sample is required before opening or skipping.
                    now = time.monotonic()
                    fresh = sample and 0 <= now - sample["at"] <= fhr_cycle.MAX_SAMPLE_GAP
                    if update.operational_state == cut_in_tracker.cut_in_state:
                        if fresh and sample["mode"] in {"compressor", "element", "combined"}:
                            auto_start = sample["at"]
                            auto_closed = now
                            cut_in_tracker = None
                            logger.record("water_draw_skipped", "skipped", event_id=cut_in_event.event_id,
                                          details={"reason": "already_heating", "mode": sample["mode"],
                                                   "operational_state": update.operational_state})
                            publish_running("Already heating. Cut-in draw skipped. Waiting for cut-out.")
                        else:
                            publish_running("Waiting for current to confirm heating.")
                        continue
                    if update.operational_state == cut_in_tracker.cut_out_state:
                        if not fresh or sample["mode"] not in fhr_cycle.OFF:
                            publish_running("Waiting for current to confirm idle before Cut-in.")
                            continue
                        cut_in_recovery_deadline = None
                action = cut_in_tracker.observe(update.operational_state)
                if action == "start_draw":
                    active_draw = _launch_water_draw(
                        cut_in_event,
                        run_directory,
                        enable_output=args.enable_water_output,
                        sensor_configuration=archived_sensor_configuration,
                        station_calibration=archived_station_calibration,
                        equipment_configuration=equipment_configuration,
                    )
                    if automatic_fhr:
                        auto_start = time.monotonic()
                    cut_in_deadline = (
                        time.monotonic() + cut_in_event.max_draw_minutes * 60.0
                    )
                    logger.record(
                        "cut_in_initial_cut_out",
                        "water_draw_started",
                        event_id=cut_in_event.event_id,
                        details={
                            "operational_state": update.operational_state,
                            "pid": active_draw.process.pid,
                            "max_draw_minutes": cut_in_event.max_draw_minutes,
                        },
                    )
                    logger.record(
                        "water_draw_started",
                        "started",
                        event_id=cut_in_event.event_id,
                        details={
                            "pid": active_draw.process.pid,
                            "draw_type": cut_in_event.draw_type,
                            "max_draw_minutes": cut_in_event.max_draw_minutes,
                        },
                    )
                    publish_running("Cut-in water draw started; waiting for cut-in.")
                    # Later rows in this batch predate the valve action.  The
                    # cut-in phase must be satisfied by a fresh observation.
                    break
                elif action == "stop_draw":
                    if active_draw is None:
                        raise RuntimeError("Cut-in state observed without an active water draw")
                    stop_process(
                        active_draw,
                        timeout_seconds=args.shutdown_timeout_seconds,
                        logger=logger,
                    )
                    stopped_return_code = active_draw.process.returncode
                    active_draw = None
                    cut_in_deadline = None
                    cut_in_recovery_deadline = (
                        time.monotonic() + CUT_IN_RECOVERY_TIMEOUT_SECONDS
                    )
                    recovery_deadline_at = (
                        datetime.now().astimezone()
                        + timedelta(seconds=CUT_IN_RECOVERY_TIMEOUT_SECONDS)
                    ).isoformat()
                    logger.record(
                        "water_draw_completed",
                        "ok",
                        event_id=cut_in_event.event_id,
                        details={
                            "return_code": stopped_return_code,
                            "reason": "cut_in_observed",
                        },
                    )
                    logger.record(
                        "cut_in_observed",
                        "water_stopped",
                        event_id=cut_in_event.event_id,
                        details={
                            "operational_state": update.operational_state,
                            "recovery_timeout_seconds": CUT_IN_RECOVERY_TIMEOUT_SECONDS,
                            "recovery_deadline_at": recovery_deadline_at,
                        },
                    )
                    publish_running(
                        "Water draw complete; waiting for cut-out.",
                        cut_in_phase="recovery",
                        recovery_deadline_at=recovery_deadline_at,
                    )
                    if automatic_fhr:
                        # CTA controls preconditioning. Recovery uses only live RMS current.
                        cut_in_tracker = None
                        auto_closed = time.monotonic()
                    # Do not let a cut-out row already buffered before valve
                    # closure complete the recovery phase.
                    break
                elif action == "complete":
                    completed_cut_in_id = cut_in_event.event_id
                    logger.record(
                        "cut_out_observed",
                        "completed",
                        event_id=completed_cut_in_id,
                        details={"operational_state": update.operational_state},
                    )
                    following = draws[next_draw_index] if next_draw_index < len(draws) else None
                    message = "Cut-in recovery complete; starting the dependent water draw."
                    if following is not None and following.dependent_end and following.draw_type == FHR_TEMP_DROP:
                        # DOE FHR: the first draw starts 5 minutes after this cut-out.
                        fhr_first_draw_at = time.monotonic() + FHR_FIRST_DRAW_DELAY_SECONDS
                        logger.record(
                            "fhr_first_draw_scheduled", "waiting", event_id=following.event_id,
                            details={"delay_seconds": FHR_FIRST_DRAW_DELAY_SECONDS,
                                     "after_cut_out_of": completed_cut_in_id},
                        )
                        message = "Cut-in recovery complete; FHR draw starts 5 minutes after cut-out."
                    elif following is not None and following.dependent_end:
                        released_draw_ids.add(following.event_id)
                    publish_running(
                        message,
                        cut_in_phase=None,
                        recovery_deadline_at=None,
                    )
                    cut_in_tracker = None
                    cut_in_event = None
                    cut_in_deadline = None
                    cut_in_recovery_deadline = None

            if (
                cut_in_deadline is not None
                and cut_in_event is not None
                and time.monotonic() >= cut_in_deadline
            ):
                if active_draw is not None:
                    stop_process(
                        active_draw,
                        timeout_seconds=args.shutdown_timeout_seconds,
                        logger=logger,
                    )
                    active_draw = None
                logger.record(
                    "cut_in_timeout",
                    "failed",
                    event_id=cut_in_event.event_id,
                    details={"phase": cut_in_tracker.phase if cut_in_tracker else "unknown"},
                )
                raise TimeoutError(
                    f"{cut_in_event.event_id} exceeded its Max time while the valve was open"
                )

            if (
                cut_in_recovery_deadline is not None
                and cut_in_event is not None
                and time.monotonic() >= cut_in_recovery_deadline
            ):
                logger.record(
                    "cut_in_recovery_timeout",
                    "failed",
                    event_id=cut_in_event.event_id,
                    details={
                        "phase": cut_in_tracker.phase if cut_in_tracker else "unknown",
                        "timeout_seconds": CUT_IN_RECOVERY_TIMEOUT_SECONDS,
                    },
                )
                raise TimeoutError(
                    f"{cut_in_event.event_id} did not return to its Cut-in recovery state "
                    "within 12 hours"
                )

            if automatic_fhr:
                if auto_open_pending:
                    opened = fhr_cycle.valve_open(run_directory, active_draw.event_id)
                    if opened:
                        auto_open_pending = False
                        auto_start = opened["monotonic"]
                        if fhr_hour_deadline is not None and auto_start >= fhr_hour_deadline and not auto_final:
                            # Startup latency put this opening on the far side of the deadline.
                            auto_final = True
                            logger.record("fhr_final_draw", "opened_at_deadline", event_id=active_draw.event_id,
                                          details={"stop_temp_f": fhr_previous_cut_off_f})
                        if fhr_hour_deadline is None:
                            fhr_hour_deadline = auto_start + FHR_ONE_HOUR_SECONDS
                            opened_epoch = datetime.fromisoformat(opened["timestamp_pacific"]).timestamp()
                            epoch = opened_epoch + FHR_ONE_HOUR_SECONDS
                            logger.record("fhr_one_hour", "clock_started", event_id=active_draw.event_id,
                                          details={"opened": opened["timestamp_pacific"], "deadline_epoch": epoch})
                            if deferred or ge_requested:
                                commands = fhr_cycle.first_draw_rows(
                                    opened_epoch, deferred, epoch if ge_requested else None, template.max_draw_minutes)
                                fhr_cycle.update_schedule(args.cta_schedule, commands)
                                dynamic_rows = commands
                            if deferred:
                                pending_cta = ""
                                cta_status = f"{cta_labels[deferred.event_id]} queued"
                                logger.record("fhr_cta", "queued", event_id=deferred.event_id,
                                              details={"action": deferred.action, "opened": opened["timestamp_pacific"]})
                                publish_running()
                            if ge_requested:
                                ge_scheduled = True
                                logger.record("fhr_ge", "scheduled", event_id=fhr_cycle.GE_ID,
                                              details={"epoch": math.ceil(epoch), "minutes": math.ceil(template.max_draw_minutes)})
                now = time.monotonic()
                mode = sample["mode"] if sample and 0 <= now - sample["at"] <= fhr_cycle.MAX_SAMPLE_GAP else "unavailable"
                if (ge_scheduled and sample and sample["at"] >= fhr_hour_deadline - 5
                        and (not ge_samples or sample["at"] != ge_samples[-1]["at"])):
                    ge_samples.append(sample)
                if mode != last_mode:
                    logger.record("fhr_heating", mode, details={"current_rms": sample["current"] if sample else None})
                    last_mode = mode
                if fhr_hour_deadline is not None and now >= fhr_hour_deadline and not fhr_hour_reached:
                    fhr_hour_reached = True
                    logger.record("fhr_one_hour", "reached", details={"mode": mode})
                if ge_wait_until is not None:
                    if fhr_cycle.GE_ID in cta_command_results or now >= ge_wait_until:
                        logger.record("fhr_ge", cta_command_results.get(fhr_cycle.GE_ID, "unconfirmed"),
                                      event_id=fhr_cycle.GE_ID, details={"mode": mode})
                        outcome = "completed"
                        break
                    time.sleep(0.2)
                    continue

            if active_draw is not None and active_draw.process.poll() is not None:
                return_code = active_draw.process.returncode
                completed_draw_id = active_draw.event_id
                logger.record(
                    "water_draw_completed",
                    "ok" if return_code == 0 else "failed",
                    event_id=active_draw.event_id,
                    details={"return_code": return_code},
                )
                active_draw.close_log()
                active_draw = None
                if return_code != 0:
                    if (
                        cut_in_event is not None
                        and completed_draw_id == cut_in_event.event_id
                        and return_code == 2
                    ):
                        raise TimeoutError(
                            f"{cut_in_event.event_id} exceeded its Max time while "
                            "the valve was open"
                        )
                    raise RuntimeError(f"water draw failed with code {return_code}")
                completed_event = next(draw for draw in draws if draw.event_id == completed_draw_id)
                if automatic_fhr and completed_event.draw_type == "temp drop":
                    record = read_draw_stop_record(run_directory, completed_draw_id)
                    if auto_open_pending or not record or "monotonic" not in record:
                        raise RuntimeError("Missing FHR valve timing record")
                    auto_closed = record["monotonic"]
                    fhr_previous_cut_off_f = draw_cut_off_temperature_f(run_directory, completed_draw_id)
                    if fhr_previous_cut_off_f is None:
                        raise RuntimeError("Missing FHR cutoff temperature")
                    logger.record("fhr_final_draw" if auto_final else "fhr_cut_off_recorded", "completed",
                                  event_id=completed_draw_id, details=record)
                    if auto_final or auto_closed >= fhr_hour_deadline:
                        logger.record("dependent_test_end", "triggered", details={"reason": "fhr_one_hour_end"})
                        if ge_requested:
                            ge_end = time.time() - (time.monotonic() - auto_closed)
                            ge_wait_until = time.monotonic() + 15
                            continue
                        outcome = "completed"
                        break
                    publish_running("Waiting for both heat sources to stop or the one-hour deadline.")
                if fhr_final is not None and completed_event.draw_type == FHR_TEMP_DROP:
                    fhr_previous_cut_off_f = draw_cut_off_temperature_f(run_directory, completed_draw_id)
                    logger.record("fhr_cut_off_recorded", "ok" if fhr_previous_cut_off_f is not None else "missing",
                                  event_id=completed_draw_id, details={"stop_temp_f": fhr_previous_cut_off_f})
                if fhr_final is not None and (completed_event.draw_type == FHR_FINAL or fhr_hour_reached):
                    # DOE FHR: the test ends with the final draw, or with the draw
                    # that was running at one hour (no final draw is then needed).
                    for skipped in draws[next_draw_index:]:
                        logger.record("water_draw_skipped", "skipped", event_id=skipped.event_id,
                                      details={"reason": "fhr_draw_in_progress_at_one_hour"})
                    next_draw_index = len(draws)
                    if completed_event.draw_type == FHR_FINAL:
                        stop_record = read_draw_stop_record(run_directory, completed_draw_id) or {}
                        logger.record("fhr_final_draw", "completed", event_id=completed_draw_id,
                                      details={"stop_reason": stop_record.get("stop_reason"),
                                               "volume_gal": stop_record.get("volume_gal"),
                                               "exceeded_cutoff_in_min_run": stop_record.get("exceeded_cutoff_in_min_run")})
                    logger.record("dependent_test_end", "triggered", details={"reason": "fhr_one_hour_end"})
                    outcome = "completed"
                    break
                following_dependent = (
                    next_draw_index < len(draws) and draws[next_draw_index].dependent_end
                )
                next_draw = draws[next_draw_index] if next_draw_index < len(draws) else None
                if automatic_fhr:
                    # Dynamic draws are released below, independently of CTA recovery.
                    recovery = None
                elif (
                    next_draw is not None
                    and next_draw.draw_type == FHR_TEMP_DROP
                    and next_draw.dependent_end
                    and completed_event.draw_type != "cut-in"
                ):
                    fhr_release = FirstCutOutRelease(time.monotonic(), element_release=fhr_element_release)
                    now = time.monotonic()
                    if latest_state_at is not None and now - latest_state_at <= STATE_FRESHNESS_SECONDS:
                        fhr_release.observe_state(latest_state, now)
                    if latest_power_at is not None and now - latest_power_at <= POWER_FRESHNESS_SECONDS:
                        fhr_release.observe_power(latest_power_watts, now)
                    publish_running(
                        "Water draw complete; waiting for first heater cut-out."
                        if fhr_element_release
                        else "Water draw complete; waiting for compressor cut-out (element release disabled for this heater).",
                    )
                    logger.record("fhr_release", "waiting", event_id=next_draw.event_id,
                                  details={"after_draw": completed_draw_id, "phase": fhr_release.phase,
                                           FHR_ELEMENT_RELEASE_FIELD: fhr_element_release,
                                           **threshold_details()})
                elif next_draw is not None and next_draw.draw_type == FHR_FINAL:
                    # Nothing to release: FHR Final waits for the one-hour mark.
                    publish_running("Water draw complete; FHR final draw starts at one hour.")
                    logger.record("fhr_final_draw", "waiting", event_id=next_draw.event_id,
                                  details={"after_draw": completed_draw_id})
                elif completed_draw_id == dependent_draw_id or (
                    completed_event.draw_type in TEMP_DROP_TYPES | {"volume"} and following_dependent
                ):
                    recovery = DrawRecovery(time.monotonic(), final=completed_draw_id == dependent_draw_id)
                    if latest_state_at is not None and time.monotonic() - latest_state_at <= STATE_FRESHNESS_SECONDS:
                        recovery.observe(latest_state, time.monotonic())
                    publish_running("Water draw complete; observing heating recovery.")
                    logger.record("draw_recovery", "waiting", event_id=completed_draw_id,
                                  details={"final": recovery.final, "phase": recovery.phase})
                else:
                    publish_running("Water draw complete")

            if recovery is not None:
                recovery_action = recovery.action(time.monotonic())
                if recovery_action == "end_test":
                    for skipped in draws[next_draw_index:]:
                        logger.record("water_draw_skipped", "skipped", event_id=skipped.event_id,
                                      details={"reason": "recovery_heating_not_observed"})
                    logger.record("dependent_test_end", "triggered")
                    outcome = "completed"
                    break
                if recovery_action == "next_draw":
                    released_draw_ids.add(draws[next_draw_index].event_id)
                    logger.record("draw_recovery", "completed")
                    recovery = None

            if fhr_first_draw_at is not None and time.monotonic() >= fhr_first_draw_at:
                first_fhr = draws[next_draw_index]
                released_draw_ids.add(first_fhr.event_id)
                logger.record(
                    "draw_release", "released", event_id=first_fhr.event_id,
                    details={"trigger": "cut_out_plus_5_min", "delay_seconds": FHR_FIRST_DRAW_DELAY_SECONDS},
                )
                fhr_first_draw_at = None

            if fhr_release is not None:
                fhr_action = fhr_release.action(time.monotonic())
                fhr_draw_id = draws[next_draw_index].event_id
                for name, details in fhr_release.pop_events():
                    if name == "released":
                        # The DOE 125 +/- 5 F condition applies only to element cut-out releases.
                        condition = (
                            "assumed_not_measured" if details.get("trigger") == "element_cut_out"
                            else "not_applicable"
                        )
                        logger.record("draw_release", "released", event_id=fhr_draw_id,
                                      details={**details, "temperature_condition": condition,
                                               FHR_ELEMENT_RELEASE_FIELD: fhr_element_release})
                    else:
                        logger.record(name, "observed", event_id=fhr_draw_id, details=details)
                        publish_running("FHR draw release: " + name.replace("_", " "))
                if fhr_action == "end_test" and fhr_final is not None:
                    # No heating seen: no further FHR Temp Drop, but the final draw still runs at one hour.
                    logger.record("fhr_release", "no_heating", event_id=fhr_draw_id,
                                  details={"next": "fhr_final_at_one_hour"})
                    fhr_release = None
                    fhr_action = None
                if fhr_action == "end_test":
                    for skipped in draws[next_draw_index:]:
                        logger.record("water_draw_skipped", "skipped", event_id=skipped.event_id,
                                      details={"reason": "recovery_heating_not_observed"})
                    logger.record("dependent_test_end", "triggered")
                    outcome = "completed"
                    break
                if fhr_action == "next_draw":
                    released_draw_ids.add(fhr_draw_id)
                    fhr_release = None

            if not automatic_fhr and fhr_hour_deadline is not None and not fhr_hour_reached and time.monotonic() >= fhr_hour_deadline:
                fhr_hour_reached = True
                if active_draw is not None:
                    # The running draw ends normally and then ends the test.
                    logger.record("fhr_one_hour", "draw_in_progress", event_id=active_draw.event_id)
                    publish_running("FHR one hour reached during a draw; the test ends after it.")
                else:
                    if fhr_release is not None:
                        logger.record("fhr_release", "cancelled", event_id=draws[next_draw_index].event_id,
                                      details={"reason": "fhr_one_hour_reached", "phase": fhr_release.phase})
                        fhr_release = None
                    final_index = draws.index(fhr_final)
                    for skipped in draws[next_draw_index:final_index]:
                        logger.record("water_draw_skipped", "skipped", event_id=skipped.event_id,
                                      details={"reason": "fhr_one_hour_reached"})
                    next_draw_index = final_index
                    if fhr_previous_cut_off_f is None:
                        logger.record("water_draw_skipped", "skipped", event_id=fhr_final.event_id,
                                      details={"reason": "previous_cut_off_unknown"})
                        raise RuntimeError("FHR final draw requires the previous cutoff temperature")
                    released_draw_ids.add(fhr_final.event_id)
                    logger.record("fhr_one_hour", "final_draw", event_id=fhr_final.event_id,
                                  details={"stop_temp_f": fhr_previous_cut_off_f})
                    logger.record("draw_release", "released", event_id=fhr_final.event_id,
                                  details={"trigger": "fhr_one_hour", "stop_temp_f": fhr_previous_cut_off_f})

            if automatic_fhr and auto_closed is not None and active_draw is None:
                now = time.monotonic()
                first = fhr_hour_deadline is None
                due = fhr_cycle.release_time(sample, now, auto_start, auto_closed, first)
                auto_final = not first and now >= fhr_hour_deadline
                countdown = None if due is None else math.ceil(max(0, due - now))
                if countdown != last_countdown:
                    last_countdown = countdown
                    if countdown is None or last_due != due:
                        logger.record("fhr_countdown", "reset" if due is None else "waiting",
                                      details={"remaining": countdown})
                    last_due = due
                    publish_running("Waiting for heating to stop." if due is None else
                                    f"Both heat sources off. Next draw in {countdown} s.")
                if auto_final or (due is not None and now >= due and sample["at"] >= due):
                    auto_count += 1
                    if not first:
                        event_id = "water_draw_auto_fhr_final" if auto_final else f"water_draw_auto_fhr_{auto_count}"
                        draws.append(replace(template, event_id=event_id))
                        draw_labels[event_id] = "FHR final draw" if auto_final else f"Temp Drop {auto_count}"
                    event_id = draws[next_draw_index].event_id
                    released_draw_ids.add(event_id)
                    logger.record("draw_release", "released", event_id=event_id,
                                  details={"trigger": "fhr_one_hour" if auto_final else
                                           "cut_out_plus_5_min" if first else "both_heat_sources_off"})
                    cut_in_event = None
                    cut_in_recovery_deadline = None
                    auto_closed = None
                    last_countdown = None
                    auto_open_pending = True
                    publish_running(draw_labels[event_id], cut_in_phase=None, recovery_deadline_at=None)

            if not test_end.dependent_end and elapsed >= test_end.offset_seconds:
                if active_draw is not None:
                    stop_water_draw_at_test_end(
                        active_draw,
                        timeout_seconds=args.shutdown_timeout_seconds,
                        logger=logger,
                    )
                    active_draw = None
                outcome = "completed"
                break

            while (
                next_draw_index < len(draws)
                and (
                    draws[next_draw_index].event_id in released_draw_ids
                    or (
                        not draws[next_draw_index].dependent_end
                        and elapsed >= draws[next_draw_index].offset_seconds
                    )
                )
            ):
                event = draws[next_draw_index]
                next_draw_index += 1
                released_draw_ids.discard(event.event_id)
                if active_draw is not None:
                    logger.record(
                        "water_draw_missed",
                        "failed",
                        event_id=event.event_id,
                        details={"reason": "previous_draw_still_active"},
                    )
                    raise RuntimeError("scheduled water draws overlapped at runtime")
                is_final = event.draw_type == FHR_FINAL or (automatic_fhr and auto_final)
                cutoff_args = {"stop_temp_f": fhr_previous_cut_off_f} if is_final else {}
                launch_args = cutoff_args
                if automatic_fhr and not is_final and fhr_hour_deadline is not None:
                    launch_args = {"stop_temp_f": fhr_previous_cut_off_f, "credit_after": fhr_hour_deadline}
                active_draw = _launch_water_draw(
                    event,
                    run_directory,
                    enable_output=args.enable_water_output,
                    sensor_configuration=archived_sensor_configuration,
                    station_calibration=archived_station_calibration,
                    equipment_configuration=equipment_configuration,
                    **launch_args,
                )
                logger.record(
                    "water_draw_started",
                    "started",
                    event_id=event.event_id,
                    details={
                        "pid": active_draw.process.pid,
                        "draw_type": FHR_FINAL if is_final else event.draw_type,
                        "credit_only": automatic_fhr and is_final,
                        "target_volume_gal": event.target_volume_gal,
                        "temp_drop_f": event.temp_drop_f,
                        **cutoff_args,
                    },
                )
                if fhr_final is not None and fhr_hour_deadline is None and event.draw_type == FHR_TEMP_DROP:
                    fhr_hour_deadline = time.monotonic() + FHR_ONE_HOUR_SECONDS
                    logger.record(
                        "fhr_one_hour", "clock_started", event_id=event.event_id,
                        details={"one_hour_at_pacific": pacific_timestamp(
                            utc_now() + timedelta(seconds=FHR_ONE_HOUR_SECONDS))},
                    )
                publish_running(f"{draw_labels[event.event_id]} started")

            time.sleep(0.2)

    except KeyboardInterrupt:
        outcome = "interrupted"
        logger.record("run_interrupted", "requested")
    except Exception as exc:
        outcome = "failed"
        failure_error = f"{type(exc).__name__}: {exc}"
        logger.record(
            "run_error",
            "failed",
            details={"error_type": type(exc).__name__, "message": str(exc)},
        )
        raise
    finally:
        publish_stage(
            "finalizing",
            (
                "Stop requested; returning hardware to normal and closing logs."
                if outcome == "interrupted"
                else "Scheduled test complete; returning hardware to normal and closing logs."
            ),
            result_directory=str(run_directory),
        )
        if progress is not None:
            progress.finish(
                (
                    last_elapsed if test_end.dependent_end or recovery is not None or fhr_release is not None
                    else test_end.offset_seconds if outcome == "completed"
                    else last_elapsed
                ),
                outcome,
            )

        if active_draw is not None:
            stop_process(
                active_draw,
                timeout_seconds=args.shutdown_timeout_seconds,
                logger=logger,
            )
            logger.record(
                "water_draw_shutdown", "stopped", event_id=active_draw.event_id
            )

        if dynamic_rows:
            try:
                fhr_cycle.update_schedule(args.cta_schedule, dynamic_rows, cancel=True)
            except (OSError, ValueError) as error:
                logger.record("fhr_schedule_cleanup", "failed", details={"error": str(error)})
                outcome = "failed"
                failure_error = f"Check schedule.csv for pending FHR commands: {error}"
        if controller is not None:
            if controller.process.poll() is None and controller.process.stdin is not None:
                try:
                    logger.record("cta_return_to_normal", "requested")
                    controller.process.stdin.write("z\n")
                    controller.process.stdin.flush()
                    # An accepted final Run Normal triggers two temperature reads
                    # after 30 seconds. Allow for both serial response timeouts.
                    controller.process.wait(timeout=args.shutdown_timeout_seconds + 40.0)
                    logger.record(
                        "cta_return_to_normal",
                        "completed",
                        details={"return_code": controller.process.returncode},
                    )
                except (BrokenPipeError, subprocess.TimeoutExpired) as exc:
                    logger.record(
                        "cta_return_to_normal",
                        "failed",
                        details={"message": str(exc)},
                    )
            stop_process(
                controller,
                timeout_seconds=args.shutdown_timeout_seconds,
                logger=logger,
            )

        if power is not None:
            stop_process(
                power,
                timeout_seconds=args.shutdown_timeout_seconds,
                logger=logger,
            )
            logger.record("power_monitor_shutdown", "stopped")

        if sample_dir:
            sample_dir.cleanup()
        # The recorder can fail while draining the last frames at shutdown.
        recording.check_log()
        if not recording.message and controller is not None:
            try:
                for update in cta_event_reader.read_new():
                    if update.event == "serial_recording_failed":
                        recording.record(update.result)
                        break
            except (OSError, UnicodeError, csv.Error):
                # A diagnostic read must not change the completed test outcome.
                pass
        if deferred and dynamic_rows:
            report, command_warnings = assess_deferred(run_directory, deferred, opened_epoch)
            run_warnings.extend(command_warnings)
            logger.record("fhr_cta_result", "warning" if command_warnings else "observed",
                          event_id=deferred.event_id, details=report)
        if ge_scheduled and ge_end is not None:
            report, ge_warnings = assess_ge(run_directory, math.ceil(epoch), ge_samples, ge_end)
            run_warnings.extend(ge_warnings)
            logger.record("ge_performance", "warning" if ge_warnings else "observed",
                          event_id=fhr_cycle.GE_ID, details=report)
        if recording.message:
            run_warnings.append(recording.message)
        if outcome == "completed" and run_warnings:
            outcome = "completed_with_warnings"
        for warning in run_warnings:
            logger.record("run_warning", "warning", details={"message": warning})
            print(f"CONFORMANCE_TEST_WARNING {warning}", file=sys.stderr)
        logger.record("run_finished", outcome)
        logger.close()
        if outcome == "interrupted":
            publish_stage(
                "stopped",
                "Test stopped safely; plots and automatic publishing were skipped.",
                result_directory=str(run_directory),
            )
        else:
            publish_stage(
                "generating_outputs",
                "Hardware shutdown complete; generating the report and PNG files.",
                result_directory=str(run_directory),
            )
            generate_final_outputs(run_directory)
            if not args.no_publish_results:
                publish_stage(
                    "publishing_results",
                    "Reports generated; publishing this run to GitHub.",
                    result_directory=str(run_directory),
                )
                if not publish_run_results(
                    run_directory,
                    args.test_name or safe_identifier(args.master_schedule.stem),
                    repository=args.results_root,
                ):
                    warning = "GitHub publishing failed. Results remain local. Check the runner log."
                    run_warnings.append(warning)
                    if outcome == "completed":
                        outcome = "completed_with_warnings"
            if outcome == "completed_with_warnings":
                publish_stage(outcome, "Test completed with warnings.", run_warnings=run_warnings,
                              result_directory=str(run_directory))
            if outcome == "failed":
                publish_stage(
                    "failed",
                    "Test failed.",
                    error=failure_error,
                    run_warnings=run_warnings,
                    communication_warnings=_cta_communication_warnings(run_directory),
                    result_directory=str(run_directory),
                )
    return run_directory


def main() -> int:
    args = build_parser().parse_args()
    try:
        canonical_schedule = prepare_master_schedule(
            args.master_schedule,
            args.canonical_schedule_output,
        )
        events = load_schedule(canonical_schedule)
        summary = schedule_summary(events)
        print("SCHEDULE_VALID " + json.dumps(summary, sort_keys=True))
        print(
            "OUTSIDE_COMMUNICATION_HEARTBEAT "
            + (
                "auto (CTA controller refreshes every 4 minutes)"
                if controller_outside_comm_mode(events, args.disable_outside_communication_heartbeat) == "auto"
                else "manual (explicit schedule rows only)"
            )
        )
        if args.master_schedule.suffix.lower() == ".xlsx":
            print(f"CANONICAL_SCHEDULE {canonical_schedule}")
        if not args.run_hardware:
            print("Validation only. Pass --run-hardware on the Pi to launch processes.")
            return 0
        run_directory = run_hardware_test(args, events, canonical_schedule)
        print(f"CONFORMANCE_TEST_RESULTS {run_directory}")
        return 0
    except Exception as exc:
        print(f"CONFORMANCE_TEST_ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
