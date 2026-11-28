"""HTTP routes for the GUI Live and Data pages and their static files."""

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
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


if __name__ == "__main__":
    unittest.main()
