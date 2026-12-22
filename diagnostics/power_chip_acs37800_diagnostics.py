"""Read-only ACS37800 power-chip diagnostic that saves a JSON report.

Reads the configuration registers, a series of live snapshots and an
instantaneous-sample burst, prints a summary and writes everything to
``<output folder>/acs37800_diagnostic_<host>_<time>.json``. Never writes
chip registers; register decoding lives in ``helpers_diagnostics``.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root

from smbus2 import SMBus

from diagnostics.helpers_diagnostics.helper_power_diagnostics import (
    read_configuration,
    print_configuration_summary,
    read_live_snapshot,
    print_live_snapshot,
    read_instantaneous_burst,
    parse_args,
)

from software.station.station_hardware_map import (
    ACS37800_I2C_BUS as I2C_BUS,
    ACS37800_I2C_ADDR,
)


def _report_header(args: argparse.Namespace, hostname: str, started: datetime) -> dict[str, Any]:
    return {
        "diagnostic_program": "acs37800_power_chip_diagnostic.py",
        "read_only": True,
        "hostname": hostname,
        "started_at": started.isoformat(timespec="seconds"),
        "i2c_bus": I2C_BUS,
        "i2c_device_path": f"/dev/i2c-{I2C_BUS}",
        "acs37800_i2c_address_hex": f"0x{ACS37800_I2C_ADDR:02X}",
        "settings": {
            "live_snapshot_count": args.samples,
            "live_snapshot_interval_seconds": args.interval,
            "instantaneous_burst_count": args.burst_samples,
            "instantaneous_burst_delay_seconds": args.burst_delay,
        },
    }


def _collect_readings(bus: Any, args: argparse.Namespace, report: dict[str, Any]) -> None:
    """Read configuration, live snapshots and the burst into ``report``."""
    configuration = read_configuration(bus)
    report["configuration"] = configuration
    print_configuration_summary(configuration)

    live_samples = []
    for index in range(args.samples):
        snapshot = read_live_snapshot(bus)
        live_samples.append(snapshot)
        print_live_snapshot(snapshot)
        if index < args.samples - 1 and args.interval > 0:
            time.sleep(args.interval)
    report["live_samples"] = live_samples

    if args.burst_samples > 0:
        print(f"\nCollecting {args.burst_samples} instantaneous VCODES/ICODES/PINSTANT samples...")
        report["instantaneous_burst"] = read_instantaneous_burst(bus, args.burst_samples, args.burst_delay)
    else:
        report["instantaneous_burst"] = []


def _save_report(report: dict[str, Any], folder: Path, hostname: str, started: datetime) -> Path:
    finished = datetime.now()
    report["finished_at"] = finished.isoformat(timespec="seconds")
    report["duration_seconds"] = (finished - started).total_seconds()
    filename = f"acs37800_diagnostic_{hostname}_{started.strftime('%Y-%m-%d_%H%M%S')}.json"
    output_path = folder / filename
    with output_path.open("w", encoding="utf-8") as output_file:
        json.dump(report, output_file, indent=2)
        output_file.write("\n")
    return output_path


def main() -> int:
    """Run the diagnostic; return 0, 1 after an I2C error, or 2 for bad arguments."""
    args = parse_args()
    if args.samples < 1 or args.burst_samples < 0 or args.interval < 0 or args.burst_delay < 0:
        print("Invalid sample count or delay.", file=sys.stderr)
        return 2

    hostname = socket.gethostname()
    started = datetime.now()
    args.output_folder.mkdir(parents=True, exist_ok=True)
    report = _report_header(args, hostname, started)

    print("ACS37800 power-chip diagnostic")
    print(f"Host: {hostname}")
    print(f"I2C: /dev/i2c-{I2C_BUS}, address 0x{ACS37800_I2C_ADDR:02X}")
    print("Mode: READ ONLY")

    try:
        with SMBus(I2C_BUS) as bus:
            _collect_readings(bus, args, report)
    except (OSError, PermissionError) as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)}
        print(f"\nI2C ERROR: {exc}", file=sys.stderr)
        print("Check I2C enablement, /dev/i2c-1, chip power, and address 0x60.", file=sys.stderr)

    output_path = _save_report(report, args.output_folder, hostname, started)
    print(f"\nSaved diagnostic report to: {output_path}")
    return 1 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
