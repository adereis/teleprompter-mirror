"""Tests for the server's /viewer/restore route.

The route acts on the tablet: it can bring Chrome forward and send it a
debugger gesture. So it sits behind the same trust boundary as the focus
routes, and its request can only choose between fixed actions. These tests
drive a real server with the restorer replaced by a recorder.
"""

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from loader import load_module

server = load_module("app/mirror-server.py", "mirror_server")


class RecordingRestorer:
    def __init__(self):
        self.requests = []

    def request(self, foreground=False, reload=False):
        self.requests.append({"foreground": foreground, "reload": reload})


class ViewerRestoreRouteTest(unittest.TestCase):
    def setUp(self):
        self.restorer = RecordingRestorer()
        self.addCleanup(setattr, server.Handler, "viewer", server.Handler.viewer)
        server.Handler.viewer = self.restorer

        class QuietHandler(server.Handler):
            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def post(self, body="{}", headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/viewer/restore", method="POST",
            data=body.encode(), headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read() or b"null")

    def own_origin(self):
        return {"Origin": f"http://localhost:{self.port}"}

    def test_the_viewer_queues_a_plain_restore(self):
        status, body = self.post("{}", self.own_origin())
        self.assertEqual(status, 202)
        self.assertEqual(body, {"queued": True})
        self.assertEqual(self.restorer.requests, [{"foreground": False, "reload": False}])

    def test_a_local_tool_may_ask_for_the_foreground(self):
        # The tunnel hook's curl sends no Origin, like every local tool.
        status, _ = self.post('{"foreground": true}')
        self.assertEqual(status, 202)
        self.assertEqual(self.restorer.requests, [{"foreground": True, "reload": False}])

    def test_another_origin_is_refused(self):
        status, _ = self.post('{"reload": true}', {"Origin": "https://example.com"})
        self.assertEqual(status, 403)
        self.assertEqual(self.restorer.requests, [])

    def test_flags_must_be_booleans(self):
        status, body = self.post('{"foreground": "yes"}', self.own_origin())
        self.assertEqual(status, 400)
        self.assertIn("foreground", body["error"])
        self.assertEqual(self.restorer.requests, [])

    def test_a_malformed_body_is_refused(self):
        status, _ = self.post("[", self.own_origin())
        self.assertEqual(status, 400)
        self.assertEqual(self.restorer.requests, [])

    def test_without_a_restorer_the_route_says_so(self):
        server.Handler.viewer = None
        status, body = self.post("{}", self.own_origin())
        self.assertEqual(status, 503)
        self.assertIn("not set up", body["error"])


if __name__ == "__main__":
    unittest.main()
