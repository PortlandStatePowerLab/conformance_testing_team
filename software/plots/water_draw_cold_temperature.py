"""Plot cold-water temperature, flow, CTA commands and operational states per draw."""

from __future__ import annotations

import argparse
from pathlib import Path

if __package__ in (None, ""):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from software.plots import water_draw_temperature


def generate(directory: Path, output_path: Path | None = None, *, side_by_side: bool = False) -> Path:
    return water_draw_temperature.generate(directory, output_path, side_by_side=side_by_side, cold=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--side-by-side", action="store_true")
    args = parser.parse_args()
    print(generate(args.run_directory, args.output, side_by_side=args.side_by_side))
