"""HTTP routes for the GUI Live and Data pages and their static files."""

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from software.gui.schedule_gui import ScheduleGuiHandler


class GuiServer:
    """Run a ScheduleGuiHandler on a free port with optional attribute overrides."""

    def __init__(self, **attributes):
        handler = type("TestHandler", (ScheduleGuiHandler,), {"log_message": lambda *args: None, **attributes})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.last_http_activity = 0.0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def get(self, path):
        """Return (status, content type, body bytes)."""
        try:
            with urlopen(f"http://127.0.0.1:{self.server.server_port}{path}") as response:
                return response.status, response.headers.get("Content-Type"), response.read()
        except HTTPError as error:
            with error:
                return error.code, error.headers.get("Content-Type"), error.read()

    def get_json(self, path):
        status, _, body = self.get(path)
        return status, json.loads(body)


class StaticRouteTests(unittest.TestCase):
    def test_vendored_uplot_is_served(self):
        with GuiServer() as server:
            status, content_type, body = server.get("/static/uplot-1.6.32.iife.min.js")
            css_status, css_type, _ = server.get("/static/uplot-1.6.32.min.css")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/javascript"))
        self.assertIn(b"uPlot", body)
        self.assertEqual(css_status, 200)
        self.assertTrue(css_type.startswith("text/css"))

    def test_only_listed_static_files_are_served(self):
        with GuiServer() as server:
            for path in (
                "/static/README.md",
                "/static/UPLOT_LICENSE",
                "/static/../schedule_gui.py",
                "/static/%2e%2e/schedule_gui.py",
                "/static/missing.js",
            ):
                with self.subTest(path=path):
                    self.assertEqual(server.get(path)[0], 404)


POWER_HEADER = "timestamp_pacific,monitor_elapsed_seconds,status,record_reason,real_power\n"


def power_row(second, watts):
    return f"2026-11-20T13:00:{second:02d}.000-08:00,0,ok,power_change,{watts}\n"


class LiveEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.gui_runs = root / "gui_runs"
        self.result = root / "results" / "FHR_2026_11_20_130000_PST"
        self.result.mkdir(parents=True)
        (self.result / "power.csv").write_text(POWER_HEADER + power_row(1, 380), encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def set_run(self, state, result_directory=True):
        run_dir = self.gui_runs / "run-1"
        run_dir.mkdir(parents=True, exist_ok=True)
        (self.gui_runs / "current.json").write_text(json.dumps({"run_id": "run-1"}), encoding="utf-8")
        status = {"state": state, "run_id": "run-1"}
        if result_directory:
            status["result_directory"] = str(self.result)
        (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")

    def test_no_run_returns_conflict(self):
        with GuiServer(run_directory=self.gui_runs) as server:
            status, body = server.get_json("/api/live")
        self.assertEqual(status, 409)
        self.assertIsNone(body["run"])

    def test_finished_run_returns_conflict_with_its_status(self):
        self.set_run("completed")
        with GuiServer(run_directory=self.gui_runs) as server:
            status, body = server.get_json("/api/live")
        self.assertEqual(status, 409)
        self.assertEqual(body["run"]["result_directory"], str(self.result))

    def test_launching_run_without_results_returns_empty_data(self):
        self.set_run("launching", result_directory=False)
        with GuiServer(run_directory=self.gui_runs) as server:
            status, body = server.get_json("/api/live")
        self.assertEqual(status, 200)
        self.assertIsNone(body["stats"])

    def test_cursor_returns_only_new_points(self):
        self.set_run("running")
        with GuiServer(run_directory=self.gui_runs, live_cache=type(ScheduleGuiHandler.live_cache)()) as server:
            status, first = server.get_json("/api/live")
            self.assertEqual(status, 200)
            self.assertEqual(len(first["appended"]["power_w"]), 1)
            self.assertEqual(first["stats"]["heater"]["power"]["source"], "compressor")
            cursor = json.dumps(first["cursor"])

            _, unchanged = server.get_json(f"/api/live?cursor={quote(cursor)}")
            self.assertEqual(unchanged["appended"]["power_w"], [])

            with (self.result / "power.csv").open("a", encoding="utf-8") as handle:
                handle.write(power_row(2, 5400))
            _, grown = server.get_json(f"/api/live?cursor={quote(cursor)}")
            self.assertEqual([point[1] for point in grown["appended"]["power_w"]], [5400.0])

            _, resent = server.get_json("/api/live?cursor=not-json")
            self.assertEqual(len(resent["appended"]["power_w"]), 2)

    def test_live_includes_runner_progress_when_available(self):
        self.set_run("running")
        with GuiServer(run_directory=self.gui_runs) as server:
            self.assertIsNone(server.get_json("/api/live")[1]["progress"])
            (self.gui_runs / "run-1" / "runner_progress.json").write_text(
                json.dumps({"percent": 42.0, "phase": "event"}), encoding="utf-8")
            progress = server.get_json("/api/live")[1]["progress"]
        self.assertEqual(progress, {"percent": 42.0, "phase": "event"})

    def test_live_page_is_served(self):
        with GuiServer(run_directory=self.gui_runs) as server:
            status, content_type, body = server.get("/live")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/html"))
        self.assertIn(b"/static/run_pages.js", body)

    def test_live_status_reports_whether_a_test_is_running(self):
        with GuiServer(run_directory=self.gui_runs) as server:
            self.assertFalse(server.get_json("/api/live/status")[1]["active"])
            self.set_run("running")
            self.assertTrue(server.get_json("/api/live/status")[1]["active"])
            self.set_run("completed")
            self.assertFalse(server.get_json("/api/live/status")[1]["active"])

    def test_live_polling_does_not_reset_idle_timer(self):
        self.set_run("running")
        with GuiServer(run_directory=self.gui_runs) as server:
            server.get("/api/live")
            server.get("/api/live/status")
            self.assertEqual(server.server.last_http_activity, 0.0)
            server.get("/static/uplot-1.6.32.min.css")
            self.assertGreater(server.server.last_http_activity, 0.0)


if __name__ == "__main__":
    unittest.main()
