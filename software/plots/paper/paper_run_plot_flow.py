"""Single-column EnergyTake and water-flow overlay with original colors and fill."""

from pathlib import Path
import sys

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # repo root

from software.plots.paper.paper_overlay_plot import main

if __name__ == "__main__":
    main("flow")
