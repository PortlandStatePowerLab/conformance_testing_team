"""Report run progress to the terminal and to the schedule GUI.

The GUI status-file contract lives here: when the GUI launches a run it sets
the CONFORMANCE_GUI_STAGE_PATH environment variable to a stage JSON path. The
runner then writes lifecycle stages to that file and schedule progress to
runner_progress.json beside it, which the GUI reads to show live status.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, IO

from software.common.pacific_time import pacific_timestamp
from software.scheduling.schedule_parser import ScheduleEvent


GUI_STAGE_PATH_ENV = "CONFORMANCE_GUI_STAGE_PATH"


GUI_PROGRESS_FILENAME = "runner_progress.json"


GUI_PROGRESS_INTERVAL_SECONDS = 5.0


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
