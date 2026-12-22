"""Figure creation, saving, and the CTA phase palette shared by run plots.

Only presentation helpers live here; reading run files belongs in
``software.reporting.run_files`` and per-plot layout in each plot module.
"""

from __future__ import annotations

from pathlib import Path
from typing import Tuple

from matplotlib.figure import Figure

SAVE_DPI = 160

# Background color of each CTA command phase, keyed by short phase name.
PHASE_COLORS = {
    "ALU": "#cfe8cf",
    "Load Up": "#cfe8cf",
    "Shed": "#f8d58a",
    "CP": "#f8d58a",
    "GE": "#efaaaa",
    "Normal": "#dbe6ef",
}
UNKNOWN_PHASE_COLOR = "#eeeeee"
REJECTED_PHASE_COLOR = "white"

# Background color of each operational-state verification result.
STATUS_COLORS = {
    "Pass": "#9fd39f",
    "Grace": "#ffe29a",
    "Fail": "#ee9999",
    "No expectation": "#dddddd",
}


def phase_color(name: str, accepted: bool = True) -> str:
    """Return the band color for a phase; rejected commands are drawn white."""
    if not accepted:
        return REJECTED_PHASE_COLOR
    return PHASE_COLORS.get(name, UNKNOWN_PHASE_COLOR)


def new_figure(figsize: Tuple[float, float], *, show: bool = False) -> Figure:
    """Create a figure: a pyplot window when ``show``, else an off-screen Agg figure."""
    if show:
        import matplotlib.pyplot as plt

        return plt.figure(figsize=figsize)
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    figure = Figure(figsize=figsize)
    FigureCanvasAgg(figure)
    return figure


def finish_figure(
    figure: Figure, output_path: Path | str | None, *, show: bool = False
) -> Path | None:
    """Save the figure when a path is given, then display it when ``show``.

    Returns:
        The resolved output path, or ``None`` when nothing was saved.
    """
    destination: Path | None = None
    if output_path is not None:
        destination = Path(output_path).resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        figure.savefig(destination, dpi=SAVE_DPI, bbox_inches="tight")
    if show:
        import matplotlib.pyplot as plt

        plt.show()
    return destination
