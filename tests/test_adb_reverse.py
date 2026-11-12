"""The tunnel script's outcome reporting and recovery, against fake adb.

`system/adb-reverse.sh` is what udev runs on every tablet plug-in. Its log
lines are the only record of whether the tunnel exists, and a hook that once
logged success unconditionally hid a missing tunnel for a whole login. These
tests pin the reporting: the tunnel is verified before it is claimed, and the
brightness step, which follows it, reports its own failure without failing
the unit.

They also pin the recovery from a stale adb server, the one that cached a
refusal or never noticed the tablet after a KVM switch. The script retires it
and waits for the session's unit to start a fresh one. Running any adb client
in that gap would daemonize a server inside the unit, so the fake adb flags
every call made while the server port is closed.
"""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

from loader import ROOT

SLEEP = shutil.which("sleep")


class FakeServer:
    """The adb server's port, which goes away when told to and comes back.

    `adb kill-server` (faked) creates `down` and `killed` in the state
    directory. This then closes the port, waits, and reopens it the way
    systemd's Restart= would, removing `down` before the port is back so
    that a call it flags is one made while the port really was closed.
    """

    def __init__(self, state):
        self.state = state
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        killed = self.state / "killed"
        while not self.stop.is_set():
            if killed.exists():
                killed.unlink()
                self.sock.close()
                time.sleep(0.3)
                (self.state / "down").unlink(missing_ok=True)
                self.sock = socket.create_server(("127.0.0.1", self.port))
            time.sleep(0.01)

    def close(self):
        self.stop.set()
        self.thread.join()
        self.sock.close()


class AdbReverseTest(unittest.TestCase):
    def run_script(self, listed=True, shell_status=0, server=True,
                   before="", unlisted_polls=0, adb_on_bus=False,
                   kills_needed=1, reenumerate_on_kill=False, curl_status=0):
        """Run the script against fakes.

        `adb devices` answers `before` for the first `unlisted_polls` calls
        and "device" after that, or as soon as the server has been killed
        `kills_needed` times. `reenumerate_on_kill` gives the bus fixture a
        new device number at the first kill, as a KVM switch mid-recovery
        would.
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools, state, sysfs = root / "tools", root / "state", root / "sysfs"
            for d in (tools, state, sysfs):
                d.mkdir()
            if adb_on_bus:
                (sysfs / "3-1").mkdir()
                (sysfs / "3-1" / "devnum").write_text("71\n")
                interface = sysfs / "3-1:1.2"
                interface.mkdir()
                for name, value in (("bInterfaceClass", "ff"),
                                    ("bInterfaceSubClass", "42"),
                                    ("bInterfaceProtocol", "01")):
                    (interface / name).write_text(value + "\n")
            commands = {
                "adb": f'''[ -e "$STATE/down" ] && printf 'CALLED WHILE DOWN: %s\\n' "$*" >> "$TEST_CALLS"
printf 'adb %s\\n' "$*" >> "$TEST_CALLS"
case "$1 ${{2:-}}" in
  "devices "*)
    n=$(( $(cat "$STATE/polls" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE/polls"
    kills=$(cat "$STATE/kills" 2>/dev/null || echo 0)
    entry="fixture\\tdevice"
    if [ "$kills" -lt {kills_needed} ] && [ "$n" -le {unlisted_polls} ]; then
      entry='{before and "fixture" + chr(92) + "t" + before}'
    fi
    printf 'List of devices attached\\n'; [ -n "$entry" ] && printf "$entry\\n" ;;
  "kill-server "*)
    kills=$(( $(cat "$STATE/kills" 2>/dev/null || echo 0) + 1 )); echo "$kills" > "$STATE/kills"
    {"[ \"$kills\" -eq 1 ] && echo 91 > \"$SYSFS/3-1/devnum\"" if reenumerate_on_kill else ":"}
    touch "$STATE/down" "$STATE/killed" ;;
  "reverse --list") {"echo 'UsbFfs tcp:9000 tcp:9000'" if listed else "true"} ;;
  "reverse "*) ;;
  "shell "*) exit {shell_status} ;;
esac
''',
                "logger": 'printf "%s\\n" "${@: -1}" >> "$TEST_LOG"\n',
                # Never the real one: it would reach whatever listens on the port.
                "curl": f'printf "curl %s\\n" "$*" >> "$TEST_CALLS"; exit {curl_status}\n',
                # The script's waits are real time; shrink them, keep the count.
                "sleep": f'exec {SLEEP} 0.02\n',
            }
            for name, source in commands.items():
                (tools / name).write_text("#!/bin/bash\n" + source)
                (tools / name).chmod(0o755)
            calls, log = root / "calls", root / "log"
            calls.touch()
            log.touch()
            fake = FakeServer(state) if server else None
            if fake:
                self.addCleanup(fake.close)
            port = fake.port if fake else self.unused_port()
            result = subprocess.run(
                ["bash", str(ROOT / "system/adb-reverse.sh")],
                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}",
                     "STATE": str(state), "SYSFS": str(sysfs),
                     "TEST_CALLS": str(calls),
                     "TEST_LOG": str(log), "TELEPROMPTER_PORT": "9000",
                     "TELEPROMPTER_SYSFS_USB": str(sysfs),
                     "ANDROID_ADB_SERVER_PORT": str(port)},
                capture_output=True, text=True, check=False, timeout=30,
            )
            return result, calls.read_text(), log.read_text()

    @staticmethod
    def unused_port():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    # ─── Reporting ───────────────────────────────────────────────────────

    def test_verified_tunnel_then_brightness(self):
        result, calls, log = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adb reverse tcp:9000 tcp:9000", calls)
        self.assertIn("ADB reverse ready", log)
        self.assertIn("screen_brightness 255", calls)
        self.assertIn("Tablet brightness set to max", log)

    def test_verified_tunnel_then_the_viewer_is_brought_up(self):
        result, calls, log = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        [request] = [line for line in calls.splitlines() if line.startswith("curl ")]
        self.assertIn("http://127.0.0.1:9000/viewer/restore", request)
        self.assertIn('{"foreground": true}', request)
        self.assertIn("Asked the mirror server to bring up the viewer", log)

    def test_an_unreachable_server_is_reported_but_not_fatal(self):
        result, _, log = self.run_script(curl_status=7)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Could not ask the mirror server to bring up the viewer", log)
        self.assertNotIn("Asked the mirror server", log)

    def test_brightness_failure_is_reported_but_not_fatal(self):
        result, _, log = self.run_script(shell_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ADB reverse ready", log)
        self.assertIn("Could not set tablet brightness", log)
        self.assertNotIn("brightness set to max", log)

    def test_unlisted_binding_fails_and_skips_brightness(self):
        result, calls, log = self.run_script(listed=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reported success but is not listed", log)
        self.assertNotIn("ADB reverse ready", log)
        self.assertNotIn("shell", calls)
        self.assertNotIn("curl", calls)

    def test_no_server_means_no_adb_client_at_all(self):
        # Any adb client would daemonize a server in the unit's cgroup.
        result, calls, log = self.run_script(server=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, "")
        self.assertIn("No adb server", log)

    # ─── Stale server recovery ───────────────────────────────────────────

    def test_missed_tablet_retires_the_server(self):
        # After a KVM switch: interface on the bus, adb lists nothing.
        result, calls, log = self.run_script(unlisted_polls=99, adb_on_bus=True)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertIn("adb lists no device — retiring stale adb server", log)
        self.assertEqual(calls.count("adb kill-server"), 1)
        self.assertIn("ADB reverse ready", log)

    def test_no_adb_call_while_the_server_is_down(self):
        _, calls, _ = self.run_script(unlisted_polls=99, adb_on_bus=True)
        self.assertNotIn("CALLED WHILE DOWN", calls)

    def test_a_slow_listing_is_not_mistaken_for_a_missed_one(self):
        # Listed within the grace polls: a normal plug-in, no retirement.
        result, calls, log = self.run_script(unlisted_polls=2, adb_on_bus=True)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertNotIn("kill-server", calls)

    def test_nothing_on_the_bus_ends_the_attempt_without_retiring(self):
        # Tablet switched to another machine: its return starts a new run,
        # so this one succeeds quietly rather than queueing retries.
        result, calls, log = self.run_script(unlisted_polls=6, adb_on_bus=False)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertIn("No ADB device on the bus", log)
        self.assertNotIn("kill-server", calls)
        self.assertNotIn("adb reverse", calls)

    def test_switching_again_mid_recovery_earns_another_retirement(self):
        # The fresh server can miss the next burst too; the tablet's new
        # device number shows it is a new appearance, not the same one.
        result, calls, log = self.run_script(
            unlisted_polls=99, adb_on_bus=True, kills_needed=2,
            reenumerate_on_kill=True)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertEqual(calls.count("adb kill-server"), 2)
        self.assertIn("ADB reverse ready", log)

    def test_one_appearance_is_retired_for_only_once(self):
        # Still unlisted after a fresh scan: another retirement won't help.
        result, calls, log = self.run_script(
            unlisted_polls=15, adb_on_bus=True, kills_needed=2)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertEqual(calls.count("adb kill-server"), 1)

    def test_cached_refusal_retires_without_an_early_client(self):
        # The original recovery called `adb devices` straight after
        # kill-server, which would start a server in the unit's cgroup.
        result, calls, log = self.run_script(
            before="no permissions (missing udev rules?)", unlisted_polls=99)
        self.assertEqual(result.returncode, 0, result.stderr + log)
        self.assertIn("not accessible — retiring stale adb server", log)
        self.assertNotIn("CALLED WHILE DOWN", calls)


if __name__ == "__main__":
    unittest.main()
