"""Automatic FHR cycles. Monotonic timestamps are shared by the station processes."""
import json
from dataclasses import replace
import math
import os
from pathlib import Path
import tempfile
import time

from software.runtime.heating import heating_mode
from software.scheduling.schedule_compiler import MACHINE_COLUMNS, controller_row
from software.scheduling.schedule_parser import encode_event_duration, CTA_ACTION_CODES, generate_cta_events

GE_ID = "auto_fhr_ge"
MAX_SAMPLE_GAP = 3.0
INITIAL_WAIT = 300.0
ELEMENT_CONFIRM = 5.0
OFF = {"standby", "fan"}


class HeatingSamples:
    """Track every measurement, including changes between runner polls."""

    def __init__(self):
        self.mode = "standby"
        self.last = self.heat = self.element = self.off = None

    def observe(self, now, current):
        if self.last is not None and now - self.last > MAX_SAMPLE_GAP:
            self.off = None
        self.last = now
        if current is None or not math.isfinite(current) or current < 0:
            self.mode = "invalid"
        else:
            self.mode = heating_mode(current, self.mode)
        if self.mode in {"compressor", "element", "combined"}:
            self.heat = now
        if self.mode in {"element", "combined"}:
            self.element = now
        if self.mode not in OFF:
            self.off = None
        elif self.off is None:
            self.off = now
        return dict(at=now, mode=self.mode, heat=self.heat, element=self.element,
                    off=self.off, current=current if self.mode != "invalid" else None)


def release_time(sample, now, draw_start, closed, first):
    """Require observed heating and uninterrupted, fresh fan-only or idle samples."""
    if not sample or not 0 <= now - sample["at"] <= MAX_SAMPLE_GAP:
        return None
    if sample["off"] is None or sample["heat"] is None or sample["heat"] < draw_start:
        return None
    delay = INITIAL_WAIT if first else 0
    if not first and sample["element"] is not None and sample["element"] >= draw_start:
        delay = ELEMENT_CONFIRM
    return max(closed, sample["off"]) + delay


def read_sample(path):
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def valve_open(directory, event_id):
    with (directory / (event_id + ".log")).open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line.startswith("WATER_DRAW_VALVE_OPEN ") and line.endswith("\n"):
                return json.loads(line.split(" ", 1)[1])
    return None


def first_draw_rows(opened_epoch, deferred, ge_epoch, minutes):
    """Build exact schedule lines for immediate dispatch and optional later GE."""
    rows = []
    if deferred is not None:
        fixed = replace(deferred, dependent_end=False, offset_seconds=0)
        command, = generate_cta_events([fixed])
        fields = controller_row(command, math.floor(opened_epoch))
        rows.append(",".join(str(fields[key]) for key in MACHINE_COLUMNS).encode())
    if ge_epoch is not None:
        argument = encode_event_duration(str(math.ceil(minutes))).byte_value
        code = CTA_ACTION_CODES["grid_emergency"]
        rows.append(f"{math.ceil(ge_epoch)},{code},{argument},{GE_ID},,,".encode())
    return rows


def update_schedule(path: Path, commands, *, cancel=False):
    """Insert together or remove only exact, unclaimed rows under the controller lock."""
    import fcntl
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        limit = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= limit:
                    raise TimeoutError("CTA schedule is busy")
                time.sleep(0.05)
        rows = path.read_bytes().splitlines(keepends=True)
        if not rows or not rows[0].startswith(b"# time,command,argument,event_id"):
            raise ValueError("Unexpected CTA schedule header")
        if cancel:
            kept = [row for row in rows if row.rstrip(b"\r\n") not in commands]
            if kept == rows:
                return
        else:
            ids = {command.split(b",")[3] for command in commands}
            for row in rows[1:]:
                fields = row.strip().split(b",")
                if len(fields) >= 4 and fields[3].strip() in ids:
                    raise ValueError("Duplicate FHR schedule command")
            kept = rows
            if not kept[-1].endswith(b"\n"):
                kept[-1] += b"\n"
            kept.extend(command + b"\n" for command in commands)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            name = Path(tmp.name)
            try:
                tmp.writelines(kept)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(name, path)
                os.fsync(directory)
            finally:
                name.unlink(missing_ok=True)
    finally:
        os.close(directory)
