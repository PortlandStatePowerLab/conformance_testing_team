"""Compare the controller's dispatch log with measured heating during the final draw."""
import csv
from datetime import datetime, timezone
from pathlib import Path

from software.helpers.pacific_time import pacific_timestamp
from software.runtime.fhr_cycle import GE_ID, MAX_SAMPLE_GAP, OFF

HEATING = {"element", "compressor", "combined"}


def _command(path, event_id=GE_ID):
    sent = response = result = reason = None
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("event_id") != event_id:
                    continue
                event = row.get("event")
                if event == "command_sent":
                    sent = row.get("timestamp_pacific")
                elif event in {"command_completed", "command_rejected", "command_exception", "schedule_interrupted"}:
                    response = row.get("timestamp_pacific")
                    result = (row.get("result") or event).lower() if event == "command_completed" else event
                    reason = row.get("nak_reason") or row.get("details")
    except (OSError, UnicodeError, csv.Error):
        pass
    return sent, response, result, reason


def _stamp(epoch):
    return pacific_timestamp(datetime.fromtimestamp(epoch, timezone.utc))


def assess_deferred(directory, command, opened_epoch):
    """Use the controller dispatch timestamp, rather than runner poll time."""
    sent, response, result, reason = _command(directory / "cta_events.csv", command.event_id)
    label = command.action.replace("_", " ").title()
    report = {"Command": label, "Event ID": command.event_id, "Valve opened (Pacific)": _stamp(opened_epoch),
              "Controller dispatch (Pacific)": sent or "Not recorded",
              "Controller result time (Pacific)": response or "Not recorded",
              "Command result": result or "unconfirmed", "Result detail": reason or ""}
    warnings = []
    if result != "ok":
        warnings.append(f"{label} at first Temp Drop was not confirmed ({result or 'no response'}).")
    try:
        stamp = datetime.fromisoformat(sent or "")
        if stamp.tzinfo is None:
            raise ValueError
        report["Dispatch after valve opening (s)"] = round(stamp.timestamp() - opened_epoch, 3)
    except ValueError:
        warnings.append(f"No valid controller dispatch timestamp for {label} at first Temp Drop.")
    return report, warnings


def assess_ge(directory: Path, scheduled, samples, end):
    """Report observed behavior only through valve closure, before Run Normal."""
    sent, response, result, reason = _command(directory / "cta_events.csv")
    warnings = []
    report = {
        "Scheduled (Pacific)": _stamp(scheduled),
        "Controller dispatch (Pacific)": sent or "Not recorded",
        "Controller result time (Pacific)": response or "Not recorded",
        "Command result": result or "unconfirmed",
        "Result detail": reason or "",
        "Observation end (Pacific)": _stamp(end),
        "Heating assessment": "Inconclusive",
    }
    if result != "ok":
        warnings.append("Grid Emergency was not acknowledged successfully (" + (result or "no confirmed response") + ").")
    try:
        timestamp = datetime.fromisoformat(sent or "")
        if timestamp.tzinfo is None:
            raise ValueError
        start = timestamp.timestamp()
    except ValueError:
        warnings.append("No valid Grid Emergency dispatch time. Heating response cannot be verified.")
        return report, warnings

    report["Dispatch delay (s)"] = round(start - scheduled, 3)
    before = next((s for s in reversed(samples) if s["epoch"] < start), None)
    if before and start - before["epoch"] <= MAX_SAMPLE_GAP and before["mode"] in HEATING | OFF:
        report.update({"Before GE (Pacific)": _stamp(before["epoch"]),
                       "Before GE current (A)": before["current"], "Before GE power (W)": before["watts"],
                       "Before GE mode": before["mode"]})
    else:
        before = None
        warnings.append("No fresh heating measurement immediately before Grid Emergency.")

    after = [s for s in samples if start <= s["epoch"] <= end]
    report["Samples after dispatch"] = len(after)
    report["Observation after dispatch (s)"] = round(max(0, end - start), 3)
    if not after:
        warnings.append("No measurements between Grid Emergency dispatch and valve closure.")
        return report, warnings

    times = [start] + [s["epoch"] for s in after] + [end]
    incomplete = (any(not 0 <= b - a <= MAX_SAMPLE_GAP for a, b in zip(times, times[1:]))
                  or any(s["mode"] not in HEATING | OFF for s in after))
    if incomplete:
        warnings.append("Grid Emergency monitoring had gaps or ambiguous current readings.")
    idle = before is not None and before["mode"] in OFF
    first_off = next((s for s in after if s["mode"] in OFF), None)
    if first_off:
        report["First off observation (Pacific)"] = _stamp(first_off["epoch"])
        if before and not idle:
            report["First observed off after dispatch (s)"] = round(first_off["epoch"] - start, 3)
    resumed = next((s for s in after if s["mode"] in HEATING
                    and (idle or (first_off and s["epoch"] > first_off["epoch"]))), None)
    report["Last observed mode"] = after[-1]["mode"]
    if resumed:
        report["Heating assessment"] = "Heating restarted"
        report["Heating restarted (Pacific)"] = _stamp(resumed["epoch"])
        warnings.append("Heating restarted after Grid Emergency during the draw.")
    elif not first_off and after[-1]["mode"] in HEATING:
        report["Heating assessment"] = "Heating still observed at end"
        warnings.append("Heating was still observed at the end of the draw after Grid Emergency.")
    elif not incomplete and before:
        report["Heating assessment"] = "Already off and stayed off" if idle else "Stopped and stayed off"
    return report, warnings
