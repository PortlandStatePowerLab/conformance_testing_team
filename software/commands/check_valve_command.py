"""Command-line entrypoint for the WH1 valve diagnostic."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root

from software.common.exception_notes import add_exception_note
from software.valve import build_gpio_valve
from software.valve.valve_diagnostic import MAX_PULSE_SECONDS, run_valve_diagnostic


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse and validate the command-line options."""
    parser = argparse.ArgumentParser(description="Check the WH1 valve relay path.")
    parser.add_argument("--state", choices=("off", "on"), default="on")
    parser.add_argument("--pulse-seconds", type=float, default=0.25)
    args = parser.parse_args(argv)
    if not 0.0 <= args.pulse_seconds <= MAX_PULSE_SECONDS:
        parser.error("--pulse-seconds must be between 0 and 5 seconds")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Drive the valve relay to the requested state; the valve is always cleaned up."""
    args = parse_args(argv)
    valve = build_gpio_valve()
    diagnostic_error: BaseException | None = None
    try:
        run_valve_diagnostic(
            valve=valve,
            requested_state=args.state,
            pulse_seconds=args.pulse_seconds,
        )
    except BaseException as error:
        diagnostic_error = error
        raise
    finally:
        if valve is not None:
            try:
                valve.cleanup()
            except BaseException as cleanup_error:
                if diagnostic_error is None:
                    raise
                add_exception_note(
                    diagnostic_error,
                    f"Valve cleanup also failed: {cleanup_error!r}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
