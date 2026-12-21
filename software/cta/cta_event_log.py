"""Read the CTA controller's append-only cta_events.csv log.

CtaEventReader remembers its byte position so each poll returns only newly
appended rows; CtaLogUpdate describes one row and labels command outcomes.
"""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Iterator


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
