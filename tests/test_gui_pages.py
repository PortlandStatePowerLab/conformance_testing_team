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


ORCHESTRATOR_HEADER = "timestamp_pacific,test_elapsed_seconds,event_id,event,status,details\n"


class ResultsEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.results_root = root / "conformance_runs_2027"
        self.station = self.results_root / "WH-2"
        self.gui_runs = root / "gui_runs"
        self.older = self.make_run("FHR_2026_11_19_090000_PST", "2026-11-19T09:00:00.000-08:00", draws=1)
        self.newer = self.make_run("FHR_2026_11_20_090000_PST", "2026-11-20T09:00:00.000-08:00", draws=2)
        (self.newer / "temperature_power_water.png").write_bytes(b"\x89PNG fake")
        (self.newer / "equipment.json").write_text("{}", encoding="utf-8")
        (self.station / "not_a_run").mkdir()
        self.other_station = self.results_root / "WH-3" / "OTHER_2026_11_20_090000_PST"
        self.other_station.mkdir(parents=True)
        (self.other_station / "power.csv").write_text(POWER_HEADER, encoding="utf-8")

    def tearDown(self):
        self.temporary.cleanup()

    def make_run(self, name, start, draws):
        directory = self.station / name
        directory.mkdir(parents=True)
        rows = [f"{start},0,,test_started,ok,{{}}\n"]
        rows += [f"{start},1,water_draw_{n},water_draw_started,started,{{}}\n" for n in range(1, draws + 1)]
        rows.append(f"{start[:11]}10:00:00.000-08:00,3600,,run_finished,completed,{{}}\n")
        (directory / "orchestrator_events.csv").write_text(ORCHESTRATOR_HEADER + "".join(rows), encoding="utf-8")
        (directory / "power.csv").write_text(POWER_HEADER + power_row(1, 380), encoding="utf-8")
        return directory

    def server(self):
        return GuiServer(results_root=self.results_root, hostname="WH-station2", run_directory=self.gui_runs)

    def test_data_page_is_served(self):
        with self.server() as server:
            status, content_type, body = server.get("/data")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/html"))
        self.assertIn(b"/api/results", body)

    def test_result_year_is_scoped_to_each_request(self):
        archive = self.results_root.parent / "conformance_runs" / "WH-2" / self.newer.name
        with self.server() as server:
            self.assertEqual(server.get_json("/api/results")[1]["year"], 2027)
            self.assertEqual(server.get_json("/api/results?year=2026")[1]["runs"], [])
            archive.mkdir(parents=True)
            (archive / "power.csv").write_bytes((self.newer / "power.csv").read_bytes())
            (archive / "temperature_power_water.png").write_bytes(b"archive")
            body = server.get_json("/api/results?year=2026")[1]
            self.assertEqual(body["years"], [2027, 2026])
            self.assertEqual([r["name"] for r in body["runs"]], [self.newer.name])
            base = f"/api/results/{self.newer.name}"
            self.assertEqual(server.get(base + "/data?year=2026")[0], 200)
            image = base + "/files/temperature_power_water.png"
            self.assertEqual(server.get(image + "?year=2026")[2], b"archive")
            self.assertEqual(server.get(image)[2], b"\x89PNG fake")
            for query in ("year=2025", "year=..", "year=2026&year=2027"):
                self.assertEqual(server.get(image + "?" + query)[0], 400)

    def test_lists_this_stations_runs_newest_first(self):
        with self.server() as server:
            status, body = server.get_json("/api/results")
        self.assertEqual(status, 200)
        self.assertEqual(body["station_directory"], "WH-2")
        self.assertEqual([run["name"] for run in body["runs"]], [self.newer.name, self.older.name])
        self.assertEqual(body["runs"][0]["outcome"], "completed")
        self.assertEqual(body["runs"][0]["draws"], 2)
        self.assertEqual(body["runs"][0]["duration_seconds"], 3600)

    def test_running_test_is_not_listed(self):
        run_dir = self.gui_runs / "run-1"
        run_dir.mkdir(parents=True)
        (self.gui_runs / "current.json").write_text(json.dumps({"run_id": "run-1"}), encoding="utf-8")
        (run_dir / "status.json").write_text(json.dumps(
            {"state": "running", "run_id": "run-1", "result_directory": str(self.newer)}), encoding="utf-8")
        with self.server() as server:
            names = [run["name"] for run in server.get_json("/api/results")[1]["runs"]]
        self.assertEqual(names, [self.older.name])

    def test_run_data_and_file_list(self):
        with self.server() as server:
            status, body = server.get_json(f"/api/results/{self.newer.name}/data")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["appended"]["power_w"]), 1)
        self.assertEqual(body["stats"]["finished"]["status"], "completed")
        self.assertEqual({item["name"] for item in body["files"]},
                         {"orchestrator_events.csv", "power.csv", "temperature_power_water.png"})

    def test_listed_files_can_be_downloaded(self):
        with self.server() as server:
            status, content_type, body = server.get(
                f"/api/results/{self.newer.name}/files/temperature_power_water.png")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "image/png")
        self.assertEqual(body, b"\x89PNG fake")

    def test_unlisted_paths_are_not_found(self):
        with self.server() as server:
            for path in (
                "/api/results/not_a_run/data",
                "/api/results/missing/data",
                f"/api/results/{self.newer.name}/files/equipment.json",
                f"/api/results/{self.newer.name}/files/..%2F{self.older.name}%2Fpower.csv",
                f"/api/results/..%2FWH-3%2F{self.other_station.name}/data",
                "/api/results/../WH-3/OTHER_2026_11_20_090000_PST/data",
                f"/api/results/{self.newer.name}/other",
            ):
                with self.subTest(path=path):
                    self.assertEqual(server.get(path)[0], 404)


if __name__ == "__main__":
    unittest.main()
