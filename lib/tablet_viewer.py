"""Put the tablet's viewer on screen and into fullscreen, from the laptop.

A page can only enter fullscreen in response to a tap: Chrome refuses
``requestFullscreen()`` without one. So a reload, a Chrome restart, or a tap
that toggled fullscreen off leaves the tablet showing the viewer in a window,
with Chrome's toolbar and Android's bars around it, until someone reaches over
and taps. The laptop can supply that tap instead. Chrome's DevTools protocol,
reachable through ADB whenever USB debugging is on, can evaluate script as if
it came from a user gesture (``Runtime.evaluate`` with ``userGesture``), and
that is enough for ``requestFullscreen()``.

The debug socket is forwarded only while a restore runs, and to a Unix socket
in the user's runtime directory rather than to a TCP port. Any process on the
laptop can connect to a forwarded TCP port and drive the tablet's Chrome,
including any other page open there. The runtime directory is the user's
alone, and that user can already run adb.

Like ``system/adb-reverse.sh``, nothing here may start an adb server. Every
adb client silently daemonizes one when the server's port is closed, and that
server would be born in the caller's cgroup. So the port is probed first.

The pure parts (which tab is the viewer, WebSocket framing) take values and
return values, so they are tested offline. Standard library only.
"""

import argparse
import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

import teleprompter_config

CHROME_COMPONENT = "com.android.chrome/com.google.android.apps.chrome.Main"
DEVTOOLS_SOCKET = "chrome_devtools_remote"
ADB_TIMEOUT = 10      # seconds for one adb command
CDP_TIMEOUT = 5       # seconds for one DevTools call; a page that misses it is stuck
LOAD_TIMEOUT = 20     # seconds for a page load, or for Chrome to start answering
VISIBLE_TIMEOUT = 5   # seconds for the viewer to come on screen once brought forward
LOCK_TIMEOUT = 120    # seconds to wait for another restore; each step above is bounded

# Answered by the page in one round trip. Fullscreen is only possible while
# the page is on screen, and only worth asking for while it is not already.
_STATE_JS = ("({fullscreen: !!document.fullscreenElement,"
             " visible: document.visibilityState === 'visible'})")
_FULLSCREEN_JS = ("document.documentElement.requestFullscreen()"
                  ".then(() => !!document.fullscreenElement)")

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455 section 1.3
OP_CONTINUATION, OP_TEXT, OP_BINARY = 0x0, 0x1, 0x2
OP_CLOSE, OP_PING, OP_PONG = 0x8, 0x9, 0xA
MAX_MESSAGE = 16 * 1024 * 1024  # far above any reply we ask for


class ViewerError(Exception):
    """The viewer could not be restored, with a message fit for the user."""


class PageTimeout(ViewerError):
    """The page did not answer in time, which is what a wedged renderer does."""


# ─── Pure parts ─────────────────────────────────────────────────────────


def viewer_url(port):
    return f"http://localhost:{port}/view"


def select_viewer_target(targets, port):
    """The open tab showing this server's viewer, or None.

    Matches on the URL the tablet loads through the ADB tunnel, under either
    loopback name, ignoring any query or fragment.
    """
    for target in targets:
        if target.get("type") != "page":
            continue
        parts = urllib.parse.urlsplit(target.get("url", ""))
        try:
            target_port = parts.port
        except ValueError:
            continue  # unparseable port
        if (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")
                and target_port == port and parts.path == "/view"):
            return target
    return None


def _mask(payload, key):
    return bytes(b ^ key[i % 4] for i, b in enumerate(payload))


def encode_frame(payload, opcode=OP_TEXT, mask_key=None):
    """One final client frame. Clients must mask what they send (RFC 6455 5.3)."""
    key = os.urandom(4) if mask_key is None else mask_key
    size = len(payload)
    head = bytes([0x80 | opcode])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 1 << 16:
        head += bytes([0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + size.to_bytes(8, "big")
    return head + key + _mask(payload, key)


def parse_frame(data):
    """Parse the frame at the start of ``data``.

    Returns ``(fin, opcode, payload, consumed)``, or None when ``data`` does
    not yet hold a whole frame. Nothing is consumed from a partial frame, so a
    read that times out halfway leaves the stream intact for the next one.
    """
    if len(data) < 2:
        return None
    first, second = data[0], data[1]
    size, pos = second & 0x7F, 2
    if size == 126:
        if len(data) < 4:
            return None
        size, pos = int.from_bytes(data[2:4], "big"), 4
    elif size == 127:
        if len(data) < 10:
            return None
        size, pos = int.from_bytes(data[2:10], "big"), 10
    if size > MAX_MESSAGE:
        raise ViewerError(f"DevTools sent a {size}-byte frame, beyond any expected reply")
    key = None
    if second & 0x80:
        if len(data) < pos + 4:
            return None
        key, pos = bytes(data[pos:pos + 4]), pos + 4
    if len(data) < pos + size:
        return None
    payload = bytes(data[pos:pos + size])
    if key:
        payload = _mask(payload, key)
    return bool(first & 0x80), first & 0x0F, payload, pos + size


def _accept_key(key):
    digest = hashlib.sha1((key + _WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


# ─── adb ────────────────────────────────────────────────────────────────


def adb_server_running(environ=None):
    """True when something listens on the adb server's port.

    Checked before any adb command, because an adb client run while the port
    is closed starts a server of its own (see the module docstring).
    """
    environ = os.environ if environ is None else environ
    port = int(environ.get("ANDROID_ADB_SERVER_PORT", "5037"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _adb(*args, timeout=ADB_TIMEOUT):
    try:
        result = subprocess.run(["adb", *args], capture_output=True, text=True,
                                timeout=timeout, check=False)
    except FileNotFoundError:
        raise ViewerError("adb is not installed") from None
    except subprocess.TimeoutExpired:
        raise ViewerError(f"adb {' '.join(args)} timed out after {timeout}s") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise ViewerError(f"adb {' '.join(args)} failed: {detail}")
    return result.stdout


def bring_chrome_to_front():
    """Wake the tablet's screen and bring Chrome forward, as its launcher icon would."""
    # WAKEUP only ever wakes, where POWER would toggle a screen that is on.
    _adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    out = _adb("shell", "am", "start", "-W", "-a", "android.intent.action.MAIN",
               "-c", "android.intent.category.LAUNCHER", "-n", CHROME_COMPONENT)
    # `am start` reports some failures on stdout with a zero exit status.
    if "Error" in out:
        raise ViewerError(f"Could not bring Chrome forward: {out.strip()}")


def runtime_dir(environ=None):
    """This project's directory under the user's private runtime directory."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_RUNTIME_DIR")
    if not base:
        raise ViewerError("XDG_RUNTIME_DIR is not set, so there is no private place "
                          "for the tablet's DevTools socket")
    path = Path(base) / "teleprompter-mirror"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def _drop_forward(spec, path):
    # Run before forwarding as well as after, to clear what a killed run left.
    # A forward that does not exist is the normal case, so adb's complaint
    # about it is expected; one that cannot be removed for another reason
    # dies with the adb server or the device, and the next run retries.
    with contextlib.suppress(subprocess.TimeoutExpired, FileNotFoundError):
        subprocess.run(["adb", "forward", "--remove", spec], capture_output=True,
                       timeout=ADB_TIMEOUT, check=False)
    # adb removes the forward but leaves the socket file behind.
    path.unlink(missing_ok=True)


@contextlib.contextmanager
def devtools_forward(directory):
    """Forward the tablet's Chrome debug socket to a private Unix socket."""
    path = directory / "devtools.sock"
    spec = f"localfilesystem:{path}"
    _drop_forward(spec, path)
    _adb("forward", spec, f"localabstract:{DEVTOOLS_SOCKET}")
    try:
        yield path
    finally:
        _drop_forward(spec, path)


@contextlib.contextmanager
def _restore_lock(directory, timeout=None):
    """Run one restore at a time across processes (the server and the CLI).

    They share the socket path, and a restore is idempotent, so waiting is
    right: the second finds the work done, or does what the first did not,
    such as bringing Chrome forward.
    """
    timeout = LOCK_TIMEOUT if timeout is None else timeout
    with open(directory / "restore.lock", "w") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ViewerError(f"Another restore held the lock for {timeout}s") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# ─── DevTools ───────────────────────────────────────────────────────────


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP over a Unix socket. Chrome's debug server ignores ``Connection:
    close``, so the reply has to be framed by Content-Length, which
    http.client already does."""

    def __init__(self, path, timeout):
        # Chrome refuses Host names other than an IP or "localhost", as a
        # guard against DNS rebinding.
        super().__init__("localhost", timeout=timeout)
        self._path = str(path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class DevTools:
    """The tablet Chrome's DevTools HTTP endpoints, through a forwarded socket."""

    def __init__(self, socket_path, timeout=None):
        self.socket_path = socket_path
        self.timeout = CDP_TIMEOUT if timeout is None else timeout

    def _http(self, method, path):
        conn = _UnixHTTPConnection(self.socket_path, self.timeout)
        try:
            conn.request(method, path)
            response = conn.getresponse()
            body = response.read().decode()
        except (OSError, http.client.HTTPException) as err:
            raise ViewerError(f"DevTools {path} did not answer: {err!r}") from err
        finally:
            conn.close()
        if response.status != 200:
            raise ViewerError(f"DevTools {path} answered {response.status}: {body.strip()[:200]}")
        return body

    def wait_ready(self, timeout=None):
        """Wait for Chrome to answer.

        Chrome creates its debug socket when it starts, so right after a
        stopped Chrome is brought forward the forward leads nowhere and adb
        closes each connection at once.
        """
        deadline = time.monotonic() + (LOAD_TIMEOUT if timeout is None else timeout)
        while True:
            try:
                self._http("GET", "/json/version")
                return
            except ViewerError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    def targets(self):
        return json.loads(self._http("GET", "/json/list"))

    def new_tab(self, url):
        # PUT: current Chrome refuses GET for /json/new as an unsafe verb.
        return json.loads(self._http("PUT", "/json/new?" + url))

    def activate(self, target_id):
        self._http("GET", "/json/activate/" + urllib.parse.quote(target_id, safe=""))

    def page(self, target):
        return PageSession.open(self.socket_path, target, self.timeout)


class PageSession:
    """A DevTools protocol session with one tab, over a WebSocket."""

    def __init__(self, sock, timeout, buffered=b""):
        self._sock = sock
        self._timeout = timeout
        self._buffer = bytearray(buffered)
        self._fragments = None  # (opcode, bytearray) of a message in pieces
        self._events = []
        self._next_id = 0

    @classmethod
    def open(cls, socket_path, target, timeout=None):
        timeout = CDP_TIMEOUT if timeout is None else timeout
        path = urllib.parse.urlsplit(target.get("webSocketDebuggerUrl", "")).path
        if not path:
            path = "/devtools/page/" + urllib.parse.quote(target["id"], safe="")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(str(socket_path))
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f"GET {path} HTTP/1.1\r\nHost: localhost\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ViewerError(f"DevTools closed the connection to {path}")
                data += chunk
                if len(data) > 65536:
                    raise ViewerError("DevTools sent an oversized handshake")
            head, rest = data.split(b"\r\n\r\n", 1)
            lines = head.decode(errors="replace").split("\r\n")
            if lines[0].split(" ")[1:2] != ["101"]:
                raise ViewerError(f"DevTools refused the session for {path}: {lines[0]}")
            headers = {}
            for line in lines[1:]:
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
            if headers.get("sec-websocket-accept") != _accept_key(key):
                raise ViewerError("DevTools answered the handshake with the wrong key")
        except OSError as err:
            sock.close()
            raise ViewerError(f"Could not open a DevTools session: {err!r}") from err
        except ViewerError:
            sock.close()
            raise
        return cls(sock, timeout, rest)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        # A close frame is a courtesy; the socket closing ends the session anyway.
        with contextlib.suppress(OSError):
            self._sock.sendall(encode_frame(b"", OP_CLOSE))
        self._sock.close()

    def _send(self, data):
        try:
            self._sock.sendall(data)
        except OSError as err:
            raise ViewerError(f"DevTools connection failed: {err!r}") from err

    def _frame(self, deadline):
        while True:
            parsed = parse_frame(self._buffer)
            if parsed:
                del self._buffer[:parsed[3]]
                return parsed[:3]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PageTimeout("The viewer page did not answer in time")
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                raise PageTimeout("The viewer page did not answer in time") from None
            except OSError as err:
                raise ViewerError(f"DevTools connection failed: {err!r}") from err
            if not chunk:
                raise ViewerError("DevTools closed the session")
            self._buffer += chunk

    def _message(self, deadline):
        """The next complete text message, answering pings along the way."""
        while True:
            fin, opcode, payload = self._frame(deadline)
            if opcode == OP_PING:
                self._send(encode_frame(payload, OP_PONG))
            elif opcode == OP_CLOSE:
                raise ViewerError("DevTools closed the session")
            elif opcode == OP_PONG:
                continue
            elif opcode == OP_CONTINUATION:
                if self._fragments is None:
                    raise ViewerError("DevTools sent a continuation with no message")
                self._fragments[1].extend(payload)
                if len(self._fragments[1]) > MAX_MESSAGE:
                    raise ViewerError("DevTools sent an oversized message")
                if fin:
                    message, self._fragments = bytes(self._fragments[1]), None
                    return message.decode()
            elif fin:
                return payload.decode()
            else:
                self._fragments = (opcode, bytearray(payload))

    def call(self, method, params=None, timeout=None):
        """Send one command and return its result, keeping events for later."""
        self._next_id += 1
        command_id = self._next_id
        message = {"id": command_id, "method": method, "params": params or {}}
        self._send(encode_frame(json.dumps(message).encode()))
        deadline = time.monotonic() + (self._timeout if timeout is None else timeout)
        while True:
            reply = json.loads(self._message(deadline))
            if reply.get("id") == command_id:
                if "error" in reply:
                    raise ViewerError(f"{method} failed: {reply['error'].get('message')}")
                return reply.get("result", {})
            if "method" in reply:
                self._events.append(reply)
            # Anything else answers an earlier call that timed out.

    def wait_event(self, method, timeout):
        deadline = time.monotonic() + timeout
        while True:
            for i, event in enumerate(self._events):
                if event["method"] == method:
                    return self._events.pop(i)
            message = json.loads(self._message(deadline))
            if "method" in message:
                self._events.append(message)

    def evaluate(self, expression, user_gesture=False, timeout=None):
        """Run an expression in the page and return its value.

        ``user_gesture`` makes Chrome treat the call as if the user had just
        tapped, which is what ``requestFullscreen()`` demands.
        """
        result = self.call("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True,
            "returnByValue": True, "userGesture": user_gesture,
        }, timeout)
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text")
            raise ViewerError(f"The viewer page refused: {text}")
        return result.get("result", {}).get("value")

    def reload(self, timeout=None):
        self.call("Page.enable")
        self._events.clear()  # only a load after this reload counts
        self.call("Page.reload", {"ignoreCache": True})
        self.wait_event("Page.loadEventFired", LOAD_TIMEOUT if timeout is None else timeout)


# ─── Restoring ──────────────────────────────────────────────────────────


def _page_state(page, wait_visible):
    """The viewer's fullscreen and visibility.

    With ``wait_visible``, waits for the page to come on screen, as it does a
    moment after Chrome is brought forward or a tab is opened. Errors other
    than a timeout are retried meanwhile, because a page that is still loading
    can lose the evaluation to its own navigation.
    """
    deadline = time.monotonic() + VISIBLE_TIMEOUT
    while True:
        try:
            state = page.evaluate(_STATE_JS)
        except PageTimeout:
            raise
        except ViewerError:
            if not wait_visible or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
            continue
        if state["visible"] or state["fullscreen"] or not wait_visible:
            return state
        if time.monotonic() >= deadline:
            raise ViewerError("The viewer did not come on screen; is the tablet locked?")
        time.sleep(0.25)


def _fullscreen(page, *, foreground, reload, done):
    if reload:
        page.reload()
        done.append("reloaded the viewer")
    try:
        state = _page_state(page, wait_visible=foreground)
    except PageTimeout:
        # A page that does not answer cannot be asked to go fullscreen. A
        # reload is the one remedy that needs nothing from it.
        page.reload()
        done.append("reloaded an unresponsive viewer")
        state = _page_state(page, wait_visible=foreground)
    if state["fullscreen"]:
        done.append("already fullscreen")
    elif not state["visible"]:
        # Only reachable without `foreground`: the user switched the tablet to
        # another tab or app after the viewer asked, and that is their call.
        done.append("viewer not on screen, left alone")
    else:
        page.evaluate(_FULLSCREEN_JS, user_gesture=True)
        done.append("entered fullscreen")
    return "; ".join(done)


def restore(port, *, foreground=False, reload=False, environ=None):
    """Make the tablet show the viewer in fullscreen, and say what was done.

    ``foreground`` is for when the tablet connects: wake it, bring Chrome
    forward, and switch to the viewer tab, opening one if there is none.
    Without it, only a viewer that is already on screen is touched.

    ``reload`` reloads the viewer first. Without it, the viewer is reloaded
    only if it does not answer.
    """
    if not adb_server_running(environ):
        raise ViewerError("No adb server is running; it belongs to "
                          "teleprompter-adb-server.service in the graphical session")
    directory = runtime_dir(environ)
    with _restore_lock(directory):
        if foreground:
            bring_chrome_to_front()
        with devtools_forward(directory) as sock:
            devtools = DevTools(sock)
            devtools.wait_ready()
            done = []
            target = select_viewer_target(devtools.targets(), port)
            if target is None:
                if not foreground:
                    return "no viewer tab is open, left alone"
                target = devtools.new_tab(viewer_url(port))
                done.append("opened the viewer")
            elif foreground:
                devtools.activate(target["id"])
            with devtools.page(target) as page:
                return _fullscreen(page, foreground=foreground, reload=reload, done=done)


class BackgroundRestorer:
    """Run restores one at a time on a worker thread, merging requests.

    The viewer asks again every few seconds while it stays out of fullscreen,
    and the tunnel hook asks on every connect, so requests overlap. A restore
    is idempotent, so the requests that arrive while one runs collapse into a
    single follow-up with the union of their options. A connect's
    ``foreground`` is therefore not lost because a plain request was running.
    """

    def __init__(self, port, restore_fn=restore, report=print, spawn=None):
        self._port = port
        self._restore = restore_fn
        self._report = report
        self._spawn = spawn or (lambda work: threading.Thread(target=work, daemon=True).start())
        self._lock = threading.Lock()
        self._pending = None
        self._running = False

    def request(self, foreground=False, reload=False):
        with self._lock:
            pending = self._pending or {"foreground": False, "reload": False}
            self._pending = {"foreground": pending["foreground"] or foreground,
                             "reload": pending["reload"] or reload}
            if self._running:
                return
            self._running = True
        self._spawn(self._drain)

    def _drain(self):
        while True:
            with self._lock:
                options, self._pending = self._pending, None
                if options is None:
                    self._running = False
                    return
            try:
                self._report(f"  [viewer] {self._restore(self._port, **options)}")
            except ViewerError as err:
                self._report(f"  [viewer] Restore failed: {err}")
            except Exception:  # noqa: BLE001 — a bug must not wedge every later restore
                self._report(f"  [viewer] Restore crashed:\n{traceback.format_exc()}")


def main(argv):
    parser = argparse.ArgumentParser(
        description="Bring the tablet's viewer on screen, in fullscreen.")
    parser.add_argument("--reload", action="store_true",
                        help="reload the viewer first (otherwise only if it is stuck)")
    args = parser.parse_args(argv)
    try:
        port = teleprompter_config.get_int("TELEPROMPTER_PORT")
        print(restore(port, foreground=True, reload=args.reload))
    except (ViewerError, ValueError) as err:
        print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
