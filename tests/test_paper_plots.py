"""Smoke-test the paper figure builders against a small synthetic run."""

import csv
import tempfile
import unittest
from pathlib import Path

from matplotlib.figure import Figure

from tests import test_run_plot


def add_water_draw(directory: Path) -> None:
    with (directory / "water_draw_1.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["timestamp_pacific", "hot_temp_f", "flow_gpm"])
        for second, (temperature, flow) in enumerate(
            [(125.0, 2.8), (124.5, 3.0), (124.0, 3.0), (123.0, 3.0)] * 10
        ):
            writer.writerow([
                f"2026-08-17T15:{10 + second // 60:02d}:{second % 60:02d}-07:00",
                temperature,
                flow,
            ])


class PaperPlotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        test_run_plot.RunPlotTests().create_run(self.directory)
        add_water_draw(self.directory)

    def assert_figure(self, figure):
        self.assertIsInstance(figure, Figure)
        self.assertTrue(figure.axes)

    def test_overlay_series_builders(self):
        from software.plots.paper.paper_flow_power import plot_paper_flow_power
        from software.plots.paper.paper_overlay_plot import (
            plot_paper_energy_take_power_water,
            plot_paper_overlay,
        )
        from software.plots.paper.paper_temperature_power import plot_paper_temperature_power
        from software.plots.paper.paper_temperature_power_water import (
            plot_paper_temperature_power_water,
        )

        for series in ("power", "flow"):
            with self.subTest(series=series):
                self.assert_figure(plot_paper_overlay(self.directory, series=series))
        self.assert_figure(plot_paper_energy_take_power_water(self.directory))
        self.assert_figure(plot_paper_flow_power(self.directory))
        self.assert_figure(plot_paper_temperature_power(self.directory))
        self.assert_figure(plot_paper_temperature_power_water(self.directory))

    def test_stacked_and_summary_builders_save_pdf_and_png(self):
        from software.plots.paper.paper_phase_summary_plot import plot_paper_phase_summary
        from software.plots.paper.paper_run_plot_water import plot_paper_run
        from software.plots.paper.paper_state_verification_plot import (
            plot_paper_state_verification,
        )
        from software.plots.paper.paper_style import save_paper
        from software.plots.paper.paper_temperature_power_water_stacked import (
            plot_paper_temperature_power_water_stacked,
        )

        figures = {
            "run": plot_paper_run(self.directory),
            "phase": plot_paper_phase_summary(self.directory),
            "state": plot_paper_state_verification(self.directory),
            "stacked": plot_paper_temperature_power_water_stacked(self.directory),
        }
        for name, figure in figures.items():
            with self.subTest(name=name):
                self.assert_figure(figure)
        output = self.directory / "paper"
        paths = save_paper(figures["phase"], self.directory, "paper_phase_summary", output)
        self.assertEqual(sorted(Path(path).suffix for path in paths), [".pdf", ".png"])

    def test_water_overlay_generator_writes_png(self):
        from software.plots.paper.generate_water_overlay_plots import generate

        output = generate(self.directory)
        self.assertTrue(output.is_file())


if __name__ == "__main__":
    unittest.main()
