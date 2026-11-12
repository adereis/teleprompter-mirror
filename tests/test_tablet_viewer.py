"""Tests for tablet_viewer, which restores the tablet's viewer from the laptop.

The WebSocket client is hand-written (the project is stdlib only), so it is
exercised against a fake of Chrome's debug socket on a real Unix socket: the
HTTP endpoints and a page session that answers DevTools commands the way the
tablet's Chrome does, including events, pings, fragmented replies and a page
that never answers. Only adb itself is faked out, by a script on PATH or by
replacing the functions that call it.
"""

import contextlib
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import loader  # noqa: F401  (importing puts lib/ on sys.path)
import tablet_viewer as tv

PORT = 8047
VIEW = f"http://localhost:{PORT}/view"
NO_ANSWER = object()  # a handler result: leave the command unanswered


def page_target(target_id, url=VIEW, kind="page"):
    return {"id": target_id, "type": kind, "url": url,
            "webSocketDebuggerUrl": f"ws://localhost/devtools/page/{target_id}"}


def server_frame(payload, opcode=tv.OP_TEXT, fin=True):
    """A frame as Chrome sends it: unmasked."""
    size = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if size < 126:
        head += bytes([size])
    elif size < 1 << 16:
        head += bytes([126]) + size.to_bytes(2, "big")
    else:
        head += bytes([127]) + size.to_bytes(8, "big")
    return head + payload


class FakeChrome:
    """Chrome's DevTools socket, serving any number of connections.

    `state` is what the viewer page reports. Handlers map a DevTools method to
    a function of its params returning a result, an `{"error": ...}` reply,
    or NO_ANSWER. `before_reply` holds raw frames sent ahead of the next
    reply, for events and pings.
    """

    def __init__(self, directory, targets=None):
        self.path = Path(directory) / "chrome.sock"
        self.targets = [page_target("P1")] if targets is None else targets
        self.state = {"fullscreen": False, "visible": True}
        self.requests = []
        self.commands = []
        self.pongs = []
        self.before_reply = []
        self.fragment_replies = False
        self.handlers = {
            "Runtime.evaluate": self.evaluate,
            "Page.enable": lambda params: {},
            "Page.reload": self.reload,
        }
        self.reloads = 0
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen()
        self.closed = False
        threading.Thread(target=self.accept, daemon=True).start()

    def close(self):
        self.closed = True
        self.sock.close()

    def evaluate(self, params):
        if "requestFullscreen" in params["expression"]:
            self.state["fullscreen"] = True
            return {"result": {"type": "boolean", "value": True}}
        return {"result": {"type": "object", "value": dict(self.state)}}

    def reload(self, params):
        self.reloads += 1
        self.before_reply.append(server_frame(json.dumps(
            {"method": "Page.frameNavigated", "params": {}}).encode()))
        return {}

    def fullscreen_requests(self):
        return [c for c in self.commands if c["method"] == "Runtime.evaluate"
                and "requestFullscreen" in c["params"]["expression"]]

    def accept(self):
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, rest = data.split(b"\r\n\r\n", 1)
            lines = head.decode().split("\r\n")
            method, path, _ = lines[0].split(" ")
            headers = {k.strip().lower(): v.strip()
                       for k, _, v in (line.partition(":") for line in lines[1:])}
            self.requests.append((method, path))
            if headers.get("upgrade") == "websocket":
                return self.websocket(conn, headers, rest)
            self.http(conn, method, path)

    def http(self, conn, method, path):
        if path == "/json/version":
            body = {"Browser": "Chrome/fixture"}
        elif path == "/json/list":
            body = self.targets
        elif path.startswith("/json/new?") and method == "PUT":
            body = page_target(f"P{len(self.targets) + 1}", url=path.split("?", 1)[1])
            self.targets.append(body)
        elif path.startswith("/json/activate/"):
            body = "Target activated"
        else:
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            return
        payload = json.dumps(body).encode()
        # Chrome keeps the connection open after replying; so does this.
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                     b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload)
        with contextlib.suppress(OSError):
            conn.recv(1)

    def websocket(self, conn, headers, buffered):
        accept = tv._accept_key(headers["sec-websocket-key"])
        conn.sendall(("HTTP/1.1 101 WebSocket Protocol Handshake\r\n"
                      "Upgrade: WebSocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        buffer = bytearray(buffered)
        while True:
            parsed = tv.parse_frame(buffer)
            if not parsed:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buffer += chunk
                continue
            del buffer[:parsed[3]]
            _, opcode, payload = parsed[:3]
            if opcode == tv.OP_CLOSE:
                return
            if opcode == tv.OP_PONG:
                self.pongs.append(payload)
                continue
            message = json.loads(payload)
            self.commands.append(message)
            result = self.handlers.get(message["method"], lambda params: {})(message["params"])
            if result is NO_ANSWER:
                continue
            reply = {"id": message["id"]}
            if isinstance(result, dict) and "error" in result:
                reply["error"] = result["error"]
            else:
                reply["result"] = result
            for frame in self.before_reply:
                conn.sendall(frame)
            self.before_reply = []
            encoded = json.dumps(reply).encode()
            if self.fragment_replies:
                half = len(encoded) // 2
                conn.sendall(server_frame(encoded[:half], tv.OP_TEXT, fin=False)
                             + server_frame(encoded[half:], tv.OP_CONTINUATION))
            else:
                conn.sendall(server_frame(encoded))
            if message["method"] == "Page.reload":
                conn.sendall(server_frame(json.dumps(
                    {"method": "Page.loadEventFired", "params": {}}).encode()))


class ChromeCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)  # registered first, so it runs last
        self.dir = Path(scratch.name)
        self.chrome = FakeChrome(self.dir)
        self.addCleanup(self.chrome.close)

    def session(self, timeout=2):
        return tv.PageSession.open(self.chrome.path, page_target("P1"), timeout)


# ─── Pure parts ─────────────────────────────────────────────────────────


class SelectViewerTargetTest(unittest.TestCase):
    def test_matches_the_viewer_under_either_loopback_name(self):
        for url in (VIEW, f"http://127.0.0.1:{PORT}/view"):
            target = page_target("A", url=url)
            self.assertIs(tv.select_viewer_target([target], PORT), target)

    def test_ignores_other_ports_paths_and_kinds(self):
        targets = [page_target("A", url=f"http://localhost:{PORT + 1}/view"),
                   page_target("B", url=f"http://localhost:{PORT}/cast"),
                   page_target("C", kind="service_worker"),
                   page_target("D", url="https://example.com/view")]
        self.assertIsNone(tv.select_viewer_target(targets, PORT))

    def test_query_and_fragment_do_not_matter(self):
        target = page_target("A", url=f"{VIEW}?debug=1#top")
        self.assertIs(tv.select_viewer_target([target], PORT), target)

    def test_unparseable_port_is_skipped(self):
        broken = page_target("A", url="http://localhost:99999999/view")
        good = page_target("B")
        self.assertIs(tv.select_viewer_target([broken, good], PORT), good)


class FrameTest(unittest.TestCase):
    KEY = b"\x01\x02\x03\x04"

    def test_round_trip_at_every_length_boundary(self):
        for size in (0, 1, 125, 126, 127, 65535, 65536, 70000):
            payload = bytes(i % 251 for i in range(size))
            frame = tv.encode_frame(payload, mask_key=self.KEY)
            self.assertEqual(tv.parse_frame(frame), (True, tv.OP_TEXT, payload, len(frame)),
                             f"size {size}")

    def test_client_frames_are_masked(self):
        frame = tv.encode_frame(b"hello", mask_key=self.KEY)
        self.assertTrue(frame[1] & 0x80)
        self.assertNotIn(b"hello", frame)

    def test_a_partial_frame_consumes_nothing(self):
        frame = tv.encode_frame(b"x" * 300, mask_key=self.KEY)
        for cut in range(len(frame)):
            self.assertIsNone(tv.parse_frame(frame[:cut]), f"cut at {cut}")

    def test_a_following_frame_is_left_in_place(self):
        first, second = server_frame(b"one"), server_frame(b"two")
        parsed = tv.parse_frame(first + second)
        self.assertEqual(parsed[2], b"one")
        self.assertEqual(parsed[3], len(first))

    def test_an_oversized_frame_is_refused(self):
        header = bytes([0x81, 127]) + (tv.MAX_MESSAGE + 1).to_bytes(8, "big")
        with self.assertRaises(tv.ViewerError):
            tv.parse_frame(header)


# ─── DevTools over the socket ───────────────────────────────────────────


class PageSessionTest(ChromeCase):
    def test_evaluate_returns_the_value_and_carries_the_gesture(self):
        with self.session() as page:
            self.assertEqual(page.evaluate("1", user_gesture=True),
                             {"fullscreen": False, "visible": True})
        params = self.chrome.commands[0]["params"]
        self.assertTrue(params["userGesture"])
        self.assertTrue(params["awaitPromise"])

    def test_events_and_pings_before_a_reply_are_handled(self):
        self.chrome.before_reply = [
            server_frame(json.dumps({"method": "Page.frameNavigated", "params": {}}).encode()),
            server_frame(b"are you there", tv.OP_PING)]
        with self.session() as page:
            self.assertEqual(page.call("Page.enable"), {})
            self.assertEqual(page.wait_event("Page.frameNavigated", 1)["method"],
                             "Page.frameNavigated")
        deadline = time.monotonic() + 2
        while not self.chrome.pongs and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.chrome.pongs, [b"are you there"])

    def test_a_fragmented_reply_is_reassembled(self):
        self.chrome.fragment_replies = True
        with self.session() as page:
            self.assertEqual(page.evaluate("1")["visible"], True)

    def test_an_unanswered_call_times_out_as_a_stuck_page(self):
        self.chrome.handlers["Runtime.evaluate"] = lambda params: NO_ANSWER
        with self.session(timeout=0.2) as page, self.assertRaises(tv.PageTimeout):
            page.evaluate("1")

    def test_a_late_reply_to_a_timed_out_call_is_ignored(self):
        late = []

        def first_unanswered(params):
            if not late:
                late.append(True)
                return NO_ANSWER
            return {"result": {"value": "second"}}

        self.chrome.handlers["Runtime.evaluate"] = first_unanswered
        with self.session(timeout=0.2) as page:
            with self.assertRaises(tv.PageTimeout):
                page.evaluate("first")
            # The first call's id is answered first, then the second's.
            self.chrome.before_reply = [server_frame(json.dumps(
                {"id": 1, "result": {"result": {"value": "first"}}}).encode())]
            self.assertEqual(page.evaluate("second"), "second")

    def test_a_page_exception_is_reported(self):
        self.chrome.handlers["Runtime.evaluate"] = lambda params: {
            "result": {"type": "object"},
            "exceptionDetails": {"text": "Uncaught",
                                 "exception": {"description": "TypeError: Permissions check failed"}}}
        with self.session() as page, self.assertRaisesRegex(tv.ViewerError, "Permissions check"):
            page.evaluate("1")

    def test_a_protocol_error_is_reported(self):
        self.chrome.handlers["Page.enable"] = lambda params: {"error": {"message": "Not allowed"}}
        with self.session() as page, self.assertRaisesRegex(tv.ViewerError, "Not allowed"):
            page.call("Page.enable")

    def test_reload_waits_for_the_load_event(self):
        with self.session() as page:
            page.reload(timeout=2)
        self.assertEqual(self.chrome.reloads, 1)
        self.assertEqual([c["method"] for c in self.chrome.commands],
                         ["Page.enable", "Page.reload"])


class DevToolsHttpTest(ChromeCase):
    def test_targets_new_tab_and_activate(self):
        devtools = tv.DevTools(self.chrome.path, timeout=2)
        self.assertEqual(devtools.targets()[0]["id"], "P1")
        self.assertEqual(devtools.new_tab(VIEW)["url"], VIEW)
        devtools.activate("P1")
        self.assertIn(("PUT", f"/json/new?{VIEW}"), self.chrome.requests)
        self.assertIn(("GET", "/json/activate/P1"), self.chrome.requests)

    def test_wait_ready_gives_up_when_nothing_answers(self):
        devtools = tv.DevTools(self.dir / "nothing.sock", timeout=0.2)
        with self.assertRaises(tv.ViewerError):
            devtools.wait_ready(timeout=0.3)


# ─── Restoring ──────────────────────────────────────────────────────────


class RestoreTest(ChromeCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.dir / "runtime"
        self.runtime.mkdir()
        self.brought_forward = []

        @contextlib.contextmanager
        def forward(directory):
            yield self.chrome.path

        for name, value in {
            "adb_server_running": lambda environ=None: True,
            "devtools_forward": forward,
            "bring_chrome_to_front": lambda: self.brought_forward.append(True),
            "CDP_TIMEOUT": 0.3, "VISIBLE_TIMEOUT": 0.5, "LOAD_TIMEOUT": 2,
        }.items():
            patcher = mock.patch.object(tv, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def restore(self, **kwargs):
        return tv.restore(PORT, environ={"XDG_RUNTIME_DIR": str(self.runtime)}, **kwargs)

    def test_a_viewer_on_screen_enters_fullscreen_with_a_gesture(self):
        self.assertEqual(self.restore(), "entered fullscreen")
        [request] = self.chrome.fullscreen_requests()
        self.assertTrue(request["params"]["userGesture"])
        self.assertEqual(self.brought_forward, [])
        self.assertNotIn(("GET", "/json/activate/P1"), self.chrome.requests)

    def test_an_already_fullscreen_viewer_is_left_as_it_is(self):
        self.chrome.state["fullscreen"] = True
        self.assertEqual(self.restore(), "already fullscreen")
        self.assertEqual(self.chrome.fullscreen_requests(), [])

    def test_a_viewer_off_screen_is_left_alone_without_foreground(self):
        # The user switched the tablet to something else after the viewer asked.
        self.chrome.state["visible"] = False
        self.assertEqual(self.restore(), "viewer not on screen, left alone")
        self.assertEqual(self.chrome.fullscreen_requests(), [])

    def test_foreground_brings_chrome_forward_and_switches_to_the_viewer(self):
        self.assertEqual(self.restore(foreground=True), "entered fullscreen")
        self.assertEqual(self.brought_forward, [True])
        self.assertIn(("GET", "/json/activate/P1"), self.chrome.requests)

    def test_foreground_opens_a_viewer_when_none_is_open(self):
        self.chrome.targets = [page_target("X", url="https://example.com/")]
        self.assertEqual(self.restore(foreground=True),
                         "opened the viewer; entered fullscreen")
        self.assertIn(("PUT", f"/json/new?{VIEW}"), self.chrome.requests)
        self.assertIn(("GET", "/devtools/page/P2"), self.chrome.requests)

    def test_without_foreground_a_missing_viewer_is_left_alone(self):
        self.chrome.targets = []
        self.assertEqual(self.restore(), "no viewer tab is open, left alone")
        self.assertFalse(any(method == "PUT" for method, _ in self.chrome.requests))

    def test_foreground_waits_for_the_viewer_to_come_on_screen(self):
        reads = []

        def evaluate(params):
            if "requestFullscreen" in params["expression"]:
                return self.chrome.evaluate(params)
            reads.append(True)
            return {"result": {"value": {"fullscreen": False, "visible": len(reads) >= 3}}}

        self.chrome.handlers["Runtime.evaluate"] = evaluate
        self.assertEqual(self.restore(foreground=True), "entered fullscreen")
        self.assertEqual(len(reads), 3)

    def test_a_viewer_that_never_comes_on_screen_is_an_error(self):
        self.chrome.state["visible"] = False
        with self.assertRaisesRegex(tv.ViewerError, "tablet locked"):
            self.restore(foreground=True)
        self.assertEqual(self.chrome.fullscreen_requests(), [])

    def test_an_unresponsive_viewer_is_reloaded(self):
        answered = []

        def stuck_until_reloaded(params):
            if not self.chrome.reloads:
                return NO_ANSWER
            answered.append(True)
            return self.chrome.evaluate(params)

        self.chrome.handlers["Runtime.evaluate"] = stuck_until_reloaded
        self.assertEqual(self.restore(),
                         "reloaded an unresponsive viewer; entered fullscreen")
        self.assertEqual(self.chrome.reloads, 1)

    def test_reload_reloads_first(self):
        self.assertEqual(self.restore(reload=True),
                         "reloaded the viewer; entered fullscreen")
        methods = [c["method"] for c in self.chrome.commands]
        self.assertLess(methods.index("Page.reload"), methods.index("Runtime.evaluate"))

    def test_a_refused_fullscreen_is_an_error(self):
        def refuse(params):
            if "requestFullscreen" in params["expression"]:
                return {"result": {}, "exceptionDetails": {"text": "Permissions check failed"}}
            return self.chrome.evaluate(params)

        self.chrome.handlers["Runtime.evaluate"] = refuse
        with self.assertRaisesRegex(tv.ViewerError, "Permissions check failed"):
            self.restore()

    def test_no_adb_server_means_no_adb_at_all(self):
        with mock.patch.object(tv, "adb_server_running", lambda environ=None: False), \
                mock.patch.object(tv, "devtools_forward") as forward:
            with self.assertRaisesRegex(tv.ViewerError, "No adb server"):
                self.restore(foreground=True)
        forward.assert_not_called()
        self.assertEqual(self.brought_forward, [])


class RestoreLockTest(unittest.TestCase):
    def test_a_second_restore_waits_and_then_gives_up(self):
        with tempfile.TemporaryDirectory() as directory:
            held, release = threading.Event(), threading.Event()

            def hold():
                with tv._restore_lock(Path(directory)):
                    held.set()
                    release.wait(5)

            thread = threading.Thread(target=hold)
            thread.start()
            held.wait(5)
            try:
                with self.assertRaisesRegex(tv.ViewerError, "held the lock"):
                    with tv._restore_lock(Path(directory), timeout=0.3):
                        pass
            finally:
                release.set()
                thread.join()
            with tv._restore_lock(Path(directory), timeout=0.3):
                pass  # free again once the holder is done


# ─── adb and the private socket ─────────────────────────────────────────


class AdbTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        tools = self.dir / "tools"
        tools.mkdir()
        self.calls = self.dir / "calls"
        adb = tools / "adb"
        # A forward creates the socket file, as the real adb server does.
        adb.write_text(f'''#!/bin/bash
printf '%s\\n' "$*" >> "{self.calls}"
if [ "$1" = forward ] && [ "$2" != --remove ]; then : > "${{2#localfilesystem:}}"; fi
if [ "$1" = forward ] && [ "$2" = --remove ]; then echo "listener not found" >&2; exit 1; fi
''')
        adb.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_forward_is_private_and_cleaned_up(self):
        directory = tv.runtime_dir({"XDG_RUNTIME_DIR": str(self.dir)})
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        sock = directory / "devtools.sock"
        sock.write_text("left by a killed run")
        with tv.devtools_forward(directory) as path:
            self.assertEqual(path, sock)
            self.assertTrue(path.exists())
        self.assertFalse(sock.exists())
        spec = f"localfilesystem:{sock}"
        self.assertEqual(self.calls.read_text().splitlines(), [
            f"forward --remove {spec}",
            f"forward {spec} localabstract:chrome_devtools_remote",
            f"forward --remove {spec}"])

    def test_the_runtime_directory_is_required(self):
        with self.assertRaisesRegex(tv.ViewerError, "XDG_RUNTIME_DIR"):
            tv.runtime_dir({})

    def test_a_failed_adb_command_is_an_error(self):
        with self.assertRaisesRegex(tv.ViewerError, "listener not found"):
            tv._adb("forward", "--remove", "tcp:1")

    def test_the_server_probe_only_connects(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            self.assertTrue(tv.adb_server_running({"ANDROID_ADB_SERVER_PORT": str(port)}))
        self.assertFalse(tv.adb_server_running({"ANDROID_ADB_SERVER_PORT": str(port)}))
        self.assertFalse(self.calls.exists())


# ─── The server's worker ────────────────────────────────────────────────


class BackgroundRestorerTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.reports, self.spawned = [], [], []

    def restorer(self, restore_fn=None):
        def record(port, **options):
            self.calls.append(options)
            return "entered fullscreen"

        return tv.BackgroundRestorer(PORT, restore_fn=restore_fn or record,
                                     report=self.reports.append,
                                     spawn=self.spawned.append)

    def test_requests_merge_while_a_worker_is_pending(self):
        restorer = self.restorer()
        restorer.request()
        restorer.request(foreground=True)
        restorer.request(reload=True)
        self.assertEqual(len(self.spawned), 1)
        self.spawned[0]()
        self.assertEqual(self.calls, [{"foreground": True, "reload": True}])

    def test_a_request_during_a_restore_runs_once_more_afterwards(self):
        restorer = None

        def restore_fn(port, **options):
            self.calls.append(options)
            if len(self.calls) == 1:
                restorer.request(foreground=True)  # the tablet connects meanwhile
            return "done"

        restorer = self.restorer(restore_fn)
        restorer.request()
        self.spawned[0]()
        self.assertEqual(self.calls, [{"foreground": False, "reload": False},
                                      {"foreground": True, "reload": False}])
        self.assertEqual(len(self.spawned), 1)
        restorer.request()
        self.assertEqual(len(self.spawned), 2)  # the first worker finished

    def test_a_failure_is_reported_and_later_requests_still_run(self):
        def fail(port, **options):
            self.calls.append(options)
            raise tv.ViewerError("No adb server is running")

        restorer = self.restorer(fail)
        restorer.request()
        self.spawned[0]()
        restorer.request()
        self.spawned[1]()
        self.assertEqual(len(self.calls), 2)
        self.assertIn("  [viewer] Restore failed: No adb server is running", self.reports)

    def test_a_bug_does_not_wedge_the_worker(self):
        def crash(port, **options):
            raise KeyError("visible")

        restorer = self.restorer(crash)
        restorer.request()
        self.spawned[0]()
        self.assertIn("Restore crashed", self.reports[0])
        self.assertIn("KeyError", self.reports[0])
        restorer.request()
        self.assertEqual(len(self.spawned), 2)


class MainTest(unittest.TestCase):
    def test_the_command_restores_in_the_foreground(self):
        seen = []

        def restore(port, **options):
            seen.append((port, options))
            return "entered fullscreen"

        with mock.patch.object(tv, "restore", restore), \
                mock.patch.dict(os.environ, {"TELEPROMPTER_PORT": "9123"}), \
                mock.patch("sys.stdout"):
            self.assertEqual(tv.main(["--reload"]), 0)
        self.assertEqual(seen, [(9123, {"foreground": True, "reload": True})])

    def test_a_failure_exits_nonzero(self):
        def restore(port, **options):
            raise tv.ViewerError("No adb server is running")

        with mock.patch.object(tv, "restore", restore), \
                mock.patch("sys.stderr"):
            self.assertEqual(tv.main([]), 1)


if __name__ == "__main__":
    unittest.main()
