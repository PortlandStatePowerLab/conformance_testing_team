"""Shared final-print sizing, export, and run bands for single-column paper figures."""

import json
import re
from pathlib import Path

from matplotlib import rc_context
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator
from matplotlib.dates import DateFormatter

from software.plots.plot_common import STATUS_COLORS, phase_color
from software.plots.state_verification_plot import StateReport, _segments, verification_status

# Fraction of the run a state segment must span to carry a label.
STATE_LABEL_MIN_FRACTION = .15
# A first phase acknowledged this soon after the start is drawn from the start.
OPENING_PHASE_SNAP_SECONDS = 60
PAPER_DPI = 300
# Horizontal margin (inches) left between the content and the page edges.
PAGE_EDGE_MARGIN_IN = 0.025


def compact_clock_labels(axis):
    """Use 24-hour labels and keep the end labels inside the axis."""
    axis.xaxis.set_major_formatter(DateFormatter("%H:%M"))
    labels = axis.get_xticklabels()
    if labels:
        labels[0].set_ha("left")
        labels[-1].set_ha("right")


def draw_state_change_dividers(axis, reports, shift):
    """Mark reported state changes without splitting verification labels."""
    for previous, current in zip(reports, reports[1:]):
        if current.code != previous.code:
            axis.axvline(shift(current.timestamp), color="0.4", linewidth=.5,
                         zorder=2)


def paper_figure(width, height):
    """Create an off-screen figure of the final printed size in inches."""
    if width <= 0 or height <= 0:
        raise ValueError("figure dimensions must be positive")
    with rc_context({"font.size": 9, "axes.labelsize": 9,
                     "xtick.labelsize": 8, "ytick.labelsize": 8,
                     "axes.linewidth": 0.6, "pdf.fonttype": 42}):
        figure = Figure(figsize=(width, height))
        FigureCanvasAgg(figure)
    return figure


def equipment_name(directory):
    """Return "<test name> — <heater display name>" for a figure title."""
    directory = Path(directory)
    path = Path(directory) / "equipment.json"
    name = ""
    if path.exists():
        name = json.loads(path.read_text(encoding="utf-8-sig")).get("display_name", "")
    test = re.split(r"_\d{4}_\d{2}_\d{2}(?:_|$)", directory.name)[0]
    test = re.split(r"-Recovery(?:-|$)", test, flags=re.IGNORECASE)[0]
    test = re.sub(r"_WH[_-]?\d+$", "", test, flags=re.IGNORECASE)
    return f"{test} — {name}" if name else test


def style_axis(axis):
    """Apply the paper tick, label, spine, and grid sizes to an axis."""
    axis.tick_params(labelsize=8, width=0.6, length=3)
    axis.yaxis.label.set_size(9)
    axis.xaxis.label.set_size(9)
    axis.yaxis.set_major_locator(MaxNLocator(nbins=3, min_n_ticks=2))
    for spine in axis.spines.values():
        spine.set_linewidth(0.6)
    axis.grid(axis="y", alpha=0.2, linewidth=0.4)


def save_paper(figure, directory, stem, output_directory=None, *, finalize_layout=None):
    """Fit content to the page width with a tiny margin; retain print sizing."""
    # Measure rendered labels rather than reserving generous fixed side margins.
    # Expand the axes, keeping the PDF at its requested physical width.
    width = figure.get_figwidth()
    for _ in range(3):
        figure.canvas.draw()
        bounds = figure.get_tightbbox(figure.canvas.get_renderer())
        left = figure.subplotpars.left + (PAGE_EDGE_MARGIN_IN - bounds.x0) / width
        right = figure.subplotpars.right + (width - PAGE_EDGE_MARGIN_IN - bounds.x1) / width
        if 0 < left < right < 1:
            figure.subplots_adjust(left=left, right=right)
    if finalize_layout is not None:
        finalize_layout(figure)
    destination = Path(output_directory or directory).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    paths = []
    for extension in ("pdf", "png"):
        path = destination / f"{stem}.{extension}"
        with rc_context({"pdf.fonttype": 42}):
            figure.savefig(path, dpi=PAPER_DPI)
        paths.append(path)
    return tuple(paths)


def draw_phase_bands(phases, start, end, shift, header, panels, *, header_fill="color",
                     rejected_suffix="\nRejected", clip_labels=False):
    """Shade command phases in the header strip and, faintly, in each panel.

    Args:
        phases: time-sorted expected phases; the last one runs to ``end``.
        shift: maps a recorded timestamp onto the display clock.
        header_fill: ``axvspan`` keyword for the header color ("color" or "facecolor").
        rejected_suffix: appended to a rejected phase's name.
    """
    for index, phase in enumerate(phases):
        begin = (start if index == 0 and (phase.timestamp - start).total_seconds()
                 <= OPENING_PHASE_SNAP_SECONDS else phase.timestamp)
        finish = phases[index + 1].timestamp if index + 1 < len(phases) else end
        color = phase_color(phase.name, phase.accepted)
        header.axvspan(shift(begin), shift(finish), **{header_fill: color})
        for axis in panels:
            axis.axvspan(shift(begin), shift(finish), color=color, alpha=.22, zorder=0)
            axis.axvline(shift(begin), color="0.4", linewidth=.4, alpha=.5)
        header.axvline(shift(begin), color="0.4", linewidth=.5)
        header.text(shift(begin + (finish - begin) / 2), .5,
                    phase.name + ("" if phase.accepted else rejected_suffix),
                    ha="center", va="center", fontsize=8, clip_on=clip_labels)


def visible_state_reports(verification, start, end, *, drop_isolated_state5):
    """Return reports inside [start, end) and before the verification end.

    With ``drop_isolated_state5``, single SGD-error reports between two
    identical states are removed (as on the screen plots).
    """
    from software.plots.run_plot_water import drop_isolated_state5 as drop

    reports = [r for r in verification.reports if start <= r.timestamp < end
               and (verification.verification_end is None or r.timestamp < verification.verification_end)]
    return drop(reports) if drop_isolated_state5 else reports


def draw_state_band(axis, reports, verification, start, end, shift, *, dividers=False):
    """Shade each report's verification status and label the long segments."""
    verification_end = min(end, verification.verification_end or end)
    for index, report in enumerate(reports):
        finish = reports[index + 1].timestamp if index + 1 < len(reports) else verification_end
        axis.axvspan(shift(report.timestamp), shift(finish), linewidth=0,
                     color=STATUS_COLORS[verification_status(report, verification.phases)])
    statuses = tuple(StateReport(r.timestamp, r.code, verification_status(r, verification.phases))
                     for r in reports)
    if dividers:
        draw_state_change_dividers(axis, reports, shift)
    for begin, finish, report in _segments(statuses, lambda r: r.name, verification_end):
        if (finish - begin).total_seconds() >= (end - start).total_seconds() * STATE_LABEL_MIN_FRACTION:
            axis.text(shift(begin + (finish - begin) / 2), .5, report.name,
                      ha="center", va="center", fontsize=8, clip_on=True)
