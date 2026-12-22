"""Export a paper overlay of hot-water temperature, power and water flow."""

from pathlib import Path
import sys

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # repo root

from software.plots.paper.paper_overlay_plot import main, plot_paper_overlay


def plot_paper_temperature_power_water(run_directory, *, width=3.5, height=2.8):
    """Return the paper overlay figure for the ``temperature_power_water`` series."""
    return plot_paper_overlay(
        run_directory, series="temperature_power_water", width=width, height=height
    )


if __name__ == "__main__":
    main("temperature_power_water")
