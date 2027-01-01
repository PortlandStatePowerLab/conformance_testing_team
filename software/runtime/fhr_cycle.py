"""Automatic FHR cycles. Monotonic timestamps are shared by the station processes."""
import json
import math
import os
from pathlib import Path
import tempfile
import time

from software.runtime.heating import heating_mode
from software.scheduling.schedule_parser import encode_event_duration, CTA_ACTION_CODES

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


def schedule_ge(path: Path, when, minutes):
    """With the controller's directory flock, insert GE or cancel an unclaimed row."""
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
        argument = encode_event_duration(str(math.ceil(minutes))).byte_value
        command = CTA_ACTION_CODES["grid_emergency"]
        suffix = f",{command},{argument},{GE_ID},,,".encode()
        kept = [r for r in rows if not (r.rstrip().endswith(suffix) and r.split(b",")[0].isdigit())]
        if when is None and kept == rows:
            return
        if when is not None:
            if any(GE_ID.encode() in row for row in rows):
                raise ValueError("Duplicate FHR GE command")
            if not kept[-1].endswith(b"\n"):
                kept[-1] += b"\n"
            kept.append(str(math.ceil(when)).encode() + suffix + b"\n")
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
