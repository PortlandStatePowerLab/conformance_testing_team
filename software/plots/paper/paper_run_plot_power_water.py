"""Preview a paper overlay of EnergyTake, power and water flow."""

from pathlib import Path
import sys

# Allow running this file directly as well as with python -m.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # repo root

from software.plots.paper.paper_overlay_plot import main, plot_paper_energy_take_power_water

if __name__ == "__main__":
    main("power_water")
