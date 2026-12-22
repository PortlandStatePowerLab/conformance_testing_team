"""HTTP route characterization for the schedule editor's GET and POST API."""

import csv
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from software.gui.schedule_files import save_schedule
from software.gui.schedule_gui import EDITOR_PATH, ScheduleGuiHandler

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MASTER_SCHEDULE = REPOSITORY_ROOT / "software" / "schedules" / "conformance_test_schedule.csv"


def master_rows():
    with MASTER_SCHEDULE.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class RouteServer:
    """Serve a configured ScheduleGuiHandler subclass on a free local port."""

    def __init__(self, **attributes):
        defaults = {"log_message": lambda *args: None, "hostname": "WH-station1",
                    "station_suffix": "WH_1", "preflight_receipts": {}}
        handler = type("RouteTestHandler", (ScheduleGuiHandler,), {**defaults, **attributes})
        self.handler = handler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.last_http_activity = 0.0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _open(self, request):
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, response.headers.get("Content-Type"), response.read()
        except HTTPError as error:
            with error:
                return error.code, error.headers.get("Content-Type"), error.read()

    def url(self, path):
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def get(self, path):
        return self._open(Request(self.url(path)))

    def get_json(self, path):
        status, _, body = self.get(path)
        return status, json.loads(body)

    def post(self, path, payload=None, raw=None):
        data = raw if raw is not None else json.dumps(payload).encode()
        request = Request(self.url(path), data=data, method="POST",
                          headers={"Content-Type": "application/json"})
        status, _, body = self._open(request)
        return status, json.loads(body)


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.schedules = root / "schedules"
        self.runs = root / "runs"
        self.saved, _ = save_schedule(self.schedules, "route_test", master_rows())

    def tearDown(self):
        self.temporary.cleanup()

    def server(self, **attributes):
        return RouteServer(schedule_directory=self.schedules, run_directory=self.runs, **attributes)


class GetRouteTests(RouteTestCase):
    def test_editor_page(self):
        with self.server() as server:
            status, content_type, body = server.get("/")
        self.assertEqual((status, content_type), (200, "text/html; charset=utf-8"))
        self.assertEqual(body, EDITOR_PATH.read_bytes())

    def test_schedule_list_and_metadata(self):
        with self.server() as server:
            self.assertEqual(server.get_json("/api/schedules"),
                             (200, {"schedules": [{"filename": "route_test.csv", "name": "route_test"}]}))
            status, metadata = server.get_json("/api/metadata")
        self.assertEqual(status, 200)
        self.assertEqual(metadata["hostname"], "WH-station1")
        self.assertEqual(metadata["station_suffix"], "WH_1")

    def test_schedule_detail(self):
        with self.server() as server:
            status, body = server.get_json("/api/schedules/route_test.csv")
            missing = server.get_json("/api/schedules/missing")
            invalid = server.get_json("/api/schedules/..%2Fescape")
        self.assertEqual(status, 200)
        self.assertEqual((body["name"], body["display_name"]), ("route_test.csv", "route_test"))
        self.assertEqual(len(body["rows"]), len(master_rows()))
        self.assertIn("enabled_events", body["summary"])
        self.assertEqual(missing, (404, {"error": "schedule not found"}))
        self.assertEqual(invalid[0], 400)
        self.assertIn("schedule name must be", invalid[1]["error"])

    def test_current_run_and_unknown_paths(self):
        with self.server() as server:
            self.assertEqual(server.get_json("/api/runs/current"), (200, {"run": None}))
            self.assertEqual(server.get_json("/nope"), (404, {"error": "not found"}))
            # Exact routes other than /live, /data and /api/results match the raw path.
            self.assertEqual(server.get_json("/api/metadata?x=1"), (404, {"error": "not found"}))
            self.assertEqual(server.get("/live?x=1")[0], 200)

    def test_get_records_activity(self):
        with self.server() as server:
            server.get("/nope")
            self.assertGreater(server.server.last_http_activity, 0.0)


class PostRouteTests(RouteTestCase):
    def test_validate_success_and_errors(self):
        with self.server() as server:
            status, body = server.post("/api/validate", {"rows": master_rows()})
            self.assertEqual(status, 200)
            self.assertTrue(body["valid"])
            rows = master_rows()
            rows[0]["enabled"] = "maybe"
            status, body = server.post("/api/validate", {"rows": rows})
        self.assertEqual(status, 400)
        self.assertEqual(body["errors"], ["row 2: must be true/false, yes/no, or 1/0"])

    def test_save_writes_schedule_and_clears_receipt(self):
        with self.server(preflight_receipts={"saved_copy.csv": time.monotonic()}) as server:
            status, body = server.post("/api/save", {"name": "saved_copy", "rows": master_rows()})
            receipts = server.handler.preflight_receipts
        self.assertEqual(status, 200)
        self.assertEqual(body["saved"], "saved_copy.csv")
        self.assertTrue((self.schedules / "saved_copy.csv").is_file())
        self.assertNotIn("saved_copy.csv", receipts)

    def test_bad_request_bodies(self):
        with self.server() as server:
            self.assertEqual(server.post("/api/validate", raw=b"[1]"),
                             (400, {"error": "request body must be a JSON object"}))
            self.assertEqual(server.post("/api/validate", raw=b"{oops"),
                             (400, {"error": "request body must be valid JSON"}))
            self.assertEqual(server.post("/api/unknown", {}), (404, {"error": "not found"}))
            self.assertEqual(server.post("/api/unknown", raw=b"[]"),
                             (400, {"error": "request body must be a JSON object"}))

    def test_start_run_requires_recent_preflight(self):
        with self.server() as server:
            status, body = server.post("/api/runs", {"filename": "route_test.csv"})
        self.assertEqual((status, body),
                         (400, {"error": "preflight must pass within five minutes before starting"}))

    def test_start_run_launches_after_preflight_receipt(self):
        receipts = {"route_test.csv": time.monotonic()}
        with patch("software.gui.schedule_gui.launch_run", return_value={"state": "launching"}) as launch:
            with self.server(preflight_receipts=receipts) as server:
                status, body = server.post("/api/runs", {"filename": "route_test.csv"})
        self.assertEqual((status, body), (202, {"run": {"state": "launching"}}))
        launch.assert_called_once_with(self.runs, self.schedules / "route_test.csv", water=True)
        self.assertNotIn("route_test.csv", receipts)

    def test_run_control_errors_without_current_run(self):
        with self.server() as server:
            self.assertEqual(server.post("/api/runs/current/dismiss", {}), (200, {"dismissed": True}))
            status, body = server.post("/api/runs/current/stop", {})
            self.assertEqual(status, 400)
            status, body = server.post("/api/runs/current/delete-results", {})
            self.assertEqual(status, 400)

    def test_preflight_rejects_missing_schedule(self):
        with self.server() as server:
            self.assertEqual(server.post("/api/preflight", {"filename": "missing.csv"}),
                             (404, {"error": "schedule not found"}))

    def test_hardware_actions_conflict_with_each_other(self):
        with self.server() as server:
            server.handler.wh_information_lock.acquire()
            try:
                self.assertEqual(server.post("/api/preflight", {"filename": "route_test.csv"}),
                                 (409, {"error": "hardware preflight cannot run during Get WH Info"}))
            finally:
                server.handler.wh_information_lock.release()
            server.handler.preflight_lock.acquire()
            try:
                self.assertEqual(server.post("/api/wh-information", {}),
                                 (409, {"error": "Get WH Info cannot run during hardware preflight"}))
            finally:
                server.handler.preflight_lock.release()

    def test_preflight_error_is_streamed(self):
        with patch("software.gui.schedule_gui.run_preflight", side_effect=RuntimeError("boom")):
            with self.server() as server:
                request = Request(server.url("/api/preflight"), method="POST",
                                  data=json.dumps({"filename": "route_test.csv"}).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    events = [json.loads(line) for line in response]
        self.assertEqual(events, [
            {"type": "start", "schedule": "route_test.csv", "water": True},
            {"type": "error", "error": "RuntimeError: boom"},
        ])

    def test_passing_preflight_records_receipt(self):
        receipts = {}
        with patch("software.gui.schedule_gui.run_preflight", return_value=[]):
            with self.server(preflight_receipts=receipts) as server:
                request = Request(server.url("/api/preflight"), method="POST",
                                  data=json.dumps({"filename": "route_test.csv"}).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    events = [json.loads(line) for line in response]
        self.assertEqual(events[-1], {"type": "summary", "passed": 0, "failed": 0, "water": True})
        self.assertIn("route_test.csv", receipts)


if __name__ == "__main__":
    unittest.main()
