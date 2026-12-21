"""Tests for the --hostname override and --preview mode of the schedule GUI."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from software.gui import schedule_gui
from software.gui.schedule_gui import (
    DEFAULT_RUN_DIRECTORY,
    DEFAULT_SCHEDULE_DIRECTORY,
    PREVIEW_DISABLED_ERROR,
    PREVIEW_RUN_DIRECTORY,
    PREVIEW_SCHEDULE_DIRECTORY,
    build_handler,
    build_parser,
    resolve_settings,
    seed_preview_schedules,
)
from tests.test_schedule_gui_routes import RouteServer, RouteTestCase, master_rows


def settings_for(*argv, hostname="WH-station3"):
    return resolve_settings(build_parser().parse_args(list(argv)), gethostname=lambda: hostname)


class SettingsTests(unittest.TestCase):
    def test_real_mode_defaults_are_unchanged(self):
        settings = settings_for()
        self.assertEqual(settings.hostname, "WH-station3")
        self.assertEqual(settings.station_suffix, "WH_3")
        self.assertEqual(settings.schedule_directory, DEFAULT_SCHEDULE_DIRECTORY)
        self.assertEqual(settings.run_directory, DEFAULT_RUN_DIRECTORY)
        self.assertFalse(settings.preview)

    def test_real_mode_still_requires_a_station_hostname(self):
        with self.assertRaisesRegex(ValueError, "not a recognized WH-station"):
            settings_for(hostname="my-laptop")

    def test_hostname_override_replaces_machine_hostname(self):
        settings = settings_for("--hostname", "WH-station2", hostname="my-laptop")
        self.assertEqual((settings.hostname, settings.station_suffix), ("WH-station2", "WH_2"))
        self.assertEqual(settings.run_directory, DEFAULT_RUN_DIRECTORY)
        with self.assertRaisesRegex(ValueError, "not a recognized WH-station"):
            settings_for("--hostname", "station-two")

    def test_preview_uses_station_one_and_preview_directories(self):
        settings = settings_for("--preview", hostname="my-laptop")
        self.assertEqual((settings.hostname, settings.station_suffix), ("WH-station1", "WH_1"))
        self.assertEqual(settings.schedule_directory, PREVIEW_SCHEDULE_DIRECTORY)
        self.assertEqual(settings.run_directory, PREVIEW_RUN_DIRECTORY)
        self.assertNotEqual(PREVIEW_SCHEDULE_DIRECTORY, DEFAULT_SCHEDULE_DIRECTORY)
        self.assertNotEqual(PREVIEW_RUN_DIRECTORY, DEFAULT_RUN_DIRECTORY)
        self.assertTrue(settings.preview)

    def test_preview_accepts_hostname_and_directory_overrides(self):
        settings = settings_for("--preview", "--hostname", "WH-station4",
                                "--schedule-directory", "/tmp/s", "--run-directory", "/tmp/r")
        self.assertEqual(settings.hostname, "WH-station4")
        self.assertEqual(settings.schedule_directory, Path("/tmp/s"))
        self.assertEqual(settings.run_directory, Path("/tmp/r"))

    def test_handler_is_configured_from_settings(self):
        handler = build_handler(settings_for("--preview"))
        self.assertTrue(handler.preview_mode)
        self.assertEqual(handler.hostname, "WH-station1")
        self.assertEqual(handler.schedule_directory, PREVIEW_SCHEDULE_DIRECTORY)
        self.assertFalse(build_handler(settings_for()).preview_mode)


class SeedPreviewSchedulesTests(unittest.TestCase):
    def test_seeds_once_from_shared_schedules(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "preview" / "schedules"
            seed_preview_schedules(destination)
            names = sorted(path.name for path in destination.iterdir())
            self.assertEqual(names, sorted(path.name for path in DEFAULT_SCHEDULE_DIRECTORY.glob("*.csv")))
            (destination / "demo.csv").write_text("edited", encoding="utf-8")
            (destination / "FHR-GE.csv").unlink()
            seed_preview_schedules(destination)
            self.assertEqual((destination / "demo.csv").read_text(encoding="utf-8"), "edited")
            self.assertFalse((destination / "FHR-GE.csv").exists())


class PreviewServerTests(RouteTestCase):
    def preview_server(self):
        return self.server(preview_mode=True)

    def test_hardware_actions_are_disabled(self):
        expected = (403, {"error": PREVIEW_DISABLED_ERROR})
        with patch.object(schedule_gui, "run_preflight") as preflight, \
                patch.object(schedule_gui, "launch_run") as launch, \
                patch.object(schedule_gui, "read_wh_information") as wh_information:
            with self.preview_server() as server:
                self.assertEqual(server.post("/api/preflight", {"filename": "route_test.csv"}), expected)
                self.assertEqual(server.post("/api/runs", {"filename": "route_test.csv"}), expected)
                self.assertEqual(server.post("/api/wh-information", {}), expected)
        preflight.assert_not_called()
        launch.assert_not_called()
        wh_information.assert_not_called()
        self.assertFalse(self.runs.exists())

    def test_editor_validation_and_saving_work(self):
        with self.preview_server() as server:
            status, body = server.post("/api/validate", {"rows": master_rows()})
            self.assertEqual(status, 200)
            self.assertTrue(body["valid"])
            status, body = server.post("/api/save", {"name": "preview_copy", "rows": master_rows()})
            self.assertEqual((status, body["saved"]), (200, "preview_copy.csv"))
            self.assertEqual(server.get_json("/api/schedules/preview_copy")[0], 200)
        self.assertTrue((self.schedules / "preview_copy.csv").is_file())

    def test_pages_show_preview_banner(self):
        with self.preview_server() as server:
            for path in ("/", "/live", "/data"):
                with self.subTest(path=path):
                    self.assertIn("Preview mode — not connected to a station".encode(), server.get(path)[2])

    def test_real_mode_has_no_banner(self):
        with self.server() as server:
            self.assertNotIn(b"preview-banner", server.get("/")[2])

    def test_metadata_uses_configured_hostname_without_refreshing_public_record(self):
        with patch.object(schedule_gui, "editor_metadata", return_value={"hostname": "WH-station1"}) as metadata:
            with self.preview_server() as server:
                server.get_json("/api/metadata")
            with self.server(hostname="WH-station2") as server:
                server.get_json("/api/metadata")
        self.assertEqual(metadata.call_args_list[0].args, ("WH-station1",))
        self.assertEqual(metadata.call_args_list[0].kwargs, {"refresh_public_equipment": False})
        self.assertEqual(metadata.call_args_list[1].args, ("WH-station2",))
        self.assertEqual(metadata.call_args_list[1].kwargs, {"refresh_public_equipment": True})


class RealModeHardwareRoutesTests(RouteTestCase):
    def test_real_mode_still_reaches_hardware_handlers(self):
        with patch.object(schedule_gui, "read_wh_information", return_value={"ok": True}):
            with RouteServer(schedule_directory=self.schedules, run_directory=self.runs) as server:
                self.assertEqual(server.post("/api/wh-information", {}), (200, {"ok": True}))
                self.assertEqual(server.post("/api/runs", {"filename": "route_test.csv"})[0], 400)


if __name__ == "__main__":
    unittest.main()
